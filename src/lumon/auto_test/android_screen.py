"""Screen actions and evidence limited to the run's own Android application."""

from __future__ import annotations

import asyncio
import base64
import re
import shlex
import struct
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from lumon.auto_test.android import AndroidApp, AndroidDevice
from lumon.auto_test.config import PlatformEnvironment
from lumon.auto_test.drivers import (
    MAX_PNG_BYTES,
    DragAction,
    KeyAction,
    ScreenPoint,
    ScreenshotAction,
    TypeAction,
    WaitAction,
    validated_png,
)
from lumon.auto_test.model import Record
from lumon.auto_test.platforms import PlatformLogin
from lumon.auto_test.process import build_environment, owned_process
from lumon.errors import PreflightError


class Tap(ScreenPoint):
    type: Literal["click"]


class AndroidRequest(Record):
    action: Tap | DragAction | TypeAction | KeyAction | ScreenshotAction | WaitAction


@dataclass(frozen=True, slots=True)
class AndroidBuild:
    app: AndroidApp
    device: AndroidDevice
    profile: str
    environment: PlatformEnvironment
    identity: str


@dataclass(slots=True)
class AndroidRecording:
    build: AndroidBuild
    path: Path
    login: PlatformLogin = field(repr=False)
    started: float = field(default_factory=time.monotonic)
    size: tuple[int, int] | None = None
    observations: int = 0
    interacted: bool = False

    @property
    def visual_evidence(self) -> bool:
        return not self.login.has_password

    async def require_target(self) -> None:
        for attempt in range(4):
            windows = await self.build.device.run("shell", "dumpsys", "window", "displays")
            focus = re.search(rb"mCurrentFocus=Window\{[^\n}]*?\s([\w.]+)/", windows)
            if focus and focus[1] == self.build.app.package.encode():
                return
            if attempt < 3:
                await asyncio.sleep(0.5)
        raise PreflightError("The Android test app is no longer in the foreground.")

    async def capture_png(self) -> bytes:
        await self.require_target()
        device = self.build.device
        # Keep raw screenshots out of command diagnostics, including on failure.
        async with (
            asyncio.timeout(10),
            owned_process(
                (device.adb, "-s", device.serial, "exec-out", "screencap", "-p"),
                read=True,
                environment=build_environment(),
            ) as process,
        ):
            assert process.stdout is not None
            image = bytearray()
            while chunk := await process.stdout.read(65536):
                image.extend(chunk)
                if len(image) > MAX_PNG_BYTES:
                    raise PreflightError("The Android screenshot is too large.")
            if await process.wait():
                raise PreflightError("Could not capture the Android test screen.")
        await self.require_target()
        png = validated_png(bytes(image))
        self.size = struct.unpack(">II", png[16:24])
        return png

    def _point(self, point: ScreenPoint) -> tuple[str, str]:
        if self.size is None or not (0 <= point.x < self.size[0] and 0 <= point.y < self.size[1]):
            raise PreflightError("The Android action is outside the captured screen.")
        return str(point.x), str(point.y)

    async def handle(self, arguments: object) -> dict[str, str]:
        try:
            action = AndroidRequest.model_validate(arguments).action
        except ValidationError:
            raise PreflightError("Invalid Android screen action.") from None
        await self.require_target()
        device = self.build.device
        if not isinstance(action, (ScreenshotAction, WaitAction)):
            self.interacted = True
        if isinstance(action, Tap):
            await device.run("shell", "input", "tap", *self._point(action))
        elif isinstance(action, DragAction):
            start, end = self._point(action.path[0]), self._point(action.path[-1])
            await device.run("shell", "input", "swipe", *start, *end, "400")
        elif isinstance(action, TypeAction):
            await self._type(self.login.placeholders().get(action.text, action.text))
        elif isinstance(action, KeyAction):
            key = {"ENTER": "66", "BACK": "4", "BACKSPACE": "67", "TAB": "61", "SPACE": "62"}.get(
                action.keys[0].upper()
            )
            if key is None:
                raise PreflightError("Unsupported Android key.")
            await device.run("shell", "input", "keyevent", key)
        await asyncio.sleep(1 if isinstance(action, WaitAction) else 0.3)
        image = await self.capture_png()
        self.observations += 1
        return {
            "type": "inputImage",
            "imageUrl": "data:image/png;base64," + base64.b64encode(image).decode(),
        }

    async def _type(self, text: str) -> None:
        if not re.fullmatch(r"[ -~]+", text) or "%s" in text:
            raise PreflightError(
                "Android text input needs printable US keyboard characters without %s."
            )
        device = self.build.device
        # Keep credentials off the host's process list and out of logs.
        payload = "input text " + shlex.quote(text.replace(" ", "%s")) + "\n"
        async with (
            asyncio.timeout(15),
            owned_process(
                (device.adb, "-s", device.serial, "shell", "-T"),
                write=True,
                environment=build_environment(),
            ) as process,
        ):
            await process.communicate(payload.encode())
            if process.returncode:
                raise PreflightError("Could not fill the Android test field.")


@asynccontextmanager
async def android_recording(
    build: AndroidBuild, path: Path, login: PlatformLogin
) -> AsyncGenerator[AndroidRecording]:
    device = build.device
    await device.launch(build.app)
    recording = AndroidRecording(build, path, login)
    await recording.require_target()
    if not recording.visual_evidence:
        yield recording
        return
    async with android_video(build, path):
        yield recording


@asynccontextmanager
async def android_video(build: AndroidBuild, path: Path) -> AsyncGenerator[None]:
    device = build.device
    # The emulator writes WebM on the host. Device screenrecord can hang on SIGINT.
    started = await device.run(
        "emu",
        "screenrecord",
        "start",
        "--size",
        "540x1080",
        "--bit-rate",
        "1M",
        "--fps",
        "12",
        str(path.resolve()),
    )
    if started.strip() != b"OK":
        raise PreflightError("Could not start Android emulator recording.")
    try:
        yield
    finally:
        stopped = await device.run("emu", "screenrecord", "stop")
        if stopped.strip() != b"OK":
            raise PreflightError("Could not finish Android emulator recording.")
        # The console acknowledges stop before the encoder finishes flushing the file.
        for _ in range(50):
            if path.is_file() and path.stat().st_size > 100:
                break
            await asyncio.sleep(0.1)
        else:
            raise PreflightError("The Android emulator did not produce a video.")
