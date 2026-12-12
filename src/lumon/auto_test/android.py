"""Build verification and a disposable Android emulator owned by one Auto Test run."""

from __future__ import annotations

import asyncio
import os
import platform
import re
import socket
from collections.abc import AsyncGenerator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from lumon.auto_test.process import build_environment, command, owned_process
from lumon.errors import PreflightError


@dataclass(frozen=True, slots=True)
class AndroidSdk:
    root: Path
    tools: Path
    image: Path

    @property
    def adb(self) -> str:
        return str(self.root / "platform-tools/adb")

    @property
    def emulator(self) -> str:
        return str(self.root / "emulator/emulator")


def android_sdk(environment: Mapping[str, str]) -> AndroidSdk:
    configured = environment.get("ANDROID_HOME") or environment.get("ANDROID_SDK_ROOT")
    default = "Library/Android/sdk" if platform.system() == "Darwin" else "Android/Sdk"
    sdk = (
        Path(configured)
        if configured
        else Path(environment.get("HOME", str(Path.home()))) / default
    )
    if not all(
        os.access(sdk / path, os.X_OK) for path in ("platform-tools/adb", "emulator/emulator")
    ):
        raise PreflightError("Install Android SDK Platform Tools and the Android Emulator.")
    tools = [
        path
        for path in (sdk / "build-tools").glob("*")
        if re.fullmatch(r"\d+(?:\.\d+)*", path.name)
        and all(os.access(path / name, os.X_OK) for name in ("aapt", "apksigner"))
    ]
    if not tools:
        raise PreflightError("Install Android SDK Build Tools with aapt and apksigner.")
    abi = "arm64-v8a" if platform.machine().lower() in {"arm64", "aarch64"} else "x86_64"
    images = [
        path.parent
        for path in (sdk / "system-images").glob(f"android-*/*/{abi}/system.img")
        if re.fullmatch(r"android-\d+(?:\.\d+)?", path.parents[2].name)
    ]
    if not images:
        raise PreflightError(f"Install a stable Android emulator system image for {abi}.")
    image = max(
        images,
        key=lambda path: (tuple(map(int, path.parents[1].name[8:].split("."))), path.parent.name),
    )
    build_tools = max(tools, key=lambda path: tuple(map(int, path.name.split("."))))
    return AndroidSdk(sdk.resolve(), build_tools, image.resolve())


@dataclass(frozen=True, slots=True)
class AndroidApp:
    apk: Path
    package: str
    activity: str
    version: str


def find_apk(checkout: Path) -> Path:
    candidates: list[Path] = []
    for directory, folders, files in checkout.walk():
        folders[:] = [
            name
            for name in folders
            if name not in {".git", ".gradle", "node_modules", "Pods", "vendor"}
        ]
        for name in files:
            if not name.endswith(".apk"):
                continue
            candidate = directory / name
            if (
                candidate.is_symlink()
                or not candidate.is_file()
                or not candidate.resolve().is_relative_to(checkout.resolve())
            ):
                raise PreflightError(
                    "The Android APK must be a regular file inside the build copy."
                )
            candidates.append(candidate)
    if len(candidates) != 1:
        raise PreflightError(
            f"Expected one Android APK in the build copy. Found {len(candidates)}."
        )
    return candidates[0]


async def verify_apk(sdk: AndroidSdk, checkout: Path) -> AndroidApp:
    apk = await asyncio.to_thread(find_apk, checkout)
    await command(
        (str(sdk.tools / "apksigner"), "verify", str(apk)), label="Verify Android APK signature"
    )
    raw = await command(
        (str(sdk.tools / "aapt"), "dump", "badging", str(apk)),
        label="Read Android APK metadata",
        read=True,
    )
    info = raw.decode(errors="replace")
    package = re.search(
        r"^package: name='([a-zA-Z][\w]*(?:\.[a-zA-Z][\w]*)+)' .*?versionName='([^'\n]*)'",
        info,
        re.M | re.ASCII,
    )
    activity = re.search(r"^launchable-activity: name='([.\w$]+)'", info, re.M | re.ASCII)
    native = re.search(r"^native-code: (.*)$", info, re.M)
    if not package or not activity:
        raise PreflightError("The Android APK needs a package name and launchable activity.")
    if native and f"'{sdk.image.name}'" not in native[1]:
        raise PreflightError(f"The APK does not support the {sdk.image.name} emulator.")
    return AndroidApp(apk, package[1], activity[1], package[2])


def _create_avd(home: Path, name: str, sdk: AndroidSdk) -> None:
    device = home / f"{name}.avd"
    device.mkdir()
    target = sdk.image.parents[1].name
    (home / f"{name}.ini").write_text(f"avd.ini.encoding=UTF-8\npath={device}\ntarget={target}\n")
    (device / "config.ini").write_text(
        f"AvdId={name}\navd.ini.displayname={name}\n"
        f"image.sysdir.1={sdk.image.relative_to(sdk.root)}/\nabi.type={sdk.image.name}\n"
        f"hw.cpu.arch={'arm64' if sdk.image.name == 'arm64-v8a' else 'x86_64'}\n"
        "hw.cpu.ncore=4\nhw.ramSize=3072\nhw.keyboard=yes\nhw.mainKeys=no\n"
        "hw.lcd.width=1080\nhw.lcd.height=2160\nhw.lcd.density=420\n"
        "disk.dataPartition.size=4G\nhw.gpu.enabled=yes\nhw.gpu.mode=auto\n"
        "hw.camera.back=none\nhw.camera.front=none\n"
    )


@dataclass(frozen=True, slots=True)
class AndroidDevice:
    adb: str
    serial: str
    name: str

    async def require_owned(self) -> None:
        identity = await command(
            (self.adb, "-s", self.serial, "emu", "avd", "name"),
            label="Confirm the Auto Test Android emulator",
            read=True,
            timeout=5,
        )
        if identity.splitlines()[:1] != [self.name.encode()]:
            raise PreflightError("The Android emulator does not belong to this Auto Test run.")

    async def run(self, *args: str, timeout: float = 30) -> bytes:
        await self.require_owned()
        return await command(
            (self.adb, "-s", self.serial, *args),
            label="Operate the Android test app",
            read=True,
            timeout=timeout,
        )

    async def install(self, app: AndroidApp) -> None:
        result = await self.run("install", str(app.apk), timeout=120)
        if b"Success" not in result.splitlines():
            raise PreflightError("Could not install the signed Android APK.")

    async def launch(self, app: AndroidApp) -> None:
        cleared = await self.run("shell", "pm", "clear", app.package)
        if cleared.strip() != b"Success":
            raise PreflightError("Could not reset the Android test app for a fresh case.")
        output = await self.run("shell", "am", "start", "-W", "-n", f"{app.package}/{app.activity}")
        if b"Status: ok" not in output:
            raise PreflightError("The Android test app failed to launch.")


async def _booted(
    sdk: AndroidSdk, name: str, console: socket.socket, process: asyncio.subprocess.Process
) -> AndroidDevice:
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(300):
            connection, _ = await loop.sock_accept(console)
            with connection:
                connection.setblocking(False)
                port = (await loop.sock_recv(connection, 32)).strip()
            if not port.isdigit() or not 5554 <= int(port) <= 5682:
                raise PreflightError("The Android emulator returned an invalid console port.")
            device = AndroidDevice(sdk.adb, f"emulator-{int(port)}", name)
            while process.returncode is None:
                # adbd may restart between first registration and Android boot completion.
                await command(
                    (sdk.adb, "-s", device.serial, "wait-for-device"),
                    label="Wait for the Android emulator",
                    timeout=240,
                )
                try:
                    booted = await device.run("shell", "getprop", "sys.boot_completed")
                except PreflightError as exc:
                    if "device offline" not in str(
                        exc
                    ) and f"device '{device.serial}' not found" not in str(exc):
                        raise
                else:
                    if booted.strip() == b"1":
                        return device
                await asyncio.sleep(1)
    except TimeoutError as exc:
        raise PreflightError("The temporary Android emulator did not boot in time.") from exc
    raise PreflightError("The temporary Android emulator stopped during startup.")


@asynccontextmanager
async def android_emulator(sdk: AndroidSdk, directory: Path) -> AsyncGenerator[AndroidDevice]:
    name = f"Lumon_{uuid4().hex}"
    with TemporaryDirectory(dir=directory, prefix="avd-") as home, socket.socket() as console:
        _create_avd(Path(home), name, sdk)
        console.bind(("127.0.0.1", 0))
        console.listen(1)
        console.setblocking(False)
        args = (
            sdk.emulator,
            "-avd",
            name,
            "-no-window",
            "-no-boot-anim",
            "-no-audio",
            "-no-snapshot",
            "-report-console",
            f"tcp:{console.getsockname()[1]},max=30",
        )
        env = {**build_environment(), "ANDROID_HOME": str(sdk.root), "ANDROID_AVD_HOME": home}
        async with owned_process(args, environment=env) as process:
            device = await _booted(sdk, name, console, process)
            yield device
