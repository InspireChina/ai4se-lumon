"""Build and run local Chromium and iOS acceptance-test targets."""

from __future__ import annotations

import asyncio
import os
import plistlib
import re
import signal
import time
from collections.abc import AsyncGenerator, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field, replace
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
from threading import Thread
from typing import cast
from urllib.parse import urlsplit
from uuid import UUID
from xml.parsers.expat import ExpatError

import httpx
from playwright.async_api import Browser, ConsoleMessage

from lumon.auto_test.config import (
    IDENTIFIER_PATTERN,
    AutoTestSettings,
    IosTarget,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    TargetSetup,
    TestEnvironment,
    WebTarget,
)
from lumon.auto_test.diagnostics import RunLog, TestRedactor
from lumon.auto_test.drivers import MAX_PNG_BYTES, Screen, WebScreen, origin, validated_png
from lumon.auto_test.ios_computer import IosScreen, prepare_ios_computer_use
from lumon.auto_test.isolation import local_chromium
from lumon.auto_test.model import PlatformTarget
from lumon.auto_test.platforms import (
    PlatformLogin,
    ios_environment,
    platform_login,
    select_ios_environment,
    select_web_environment,
)
from lumon.auto_test.process import ProcessOutput, build_environment, command, owned_process
from lumon.auto_test.sources import Sources
from lumon.auto_test.targets import (
    IosChoice,
    IosEnvironmentChoice,
    WebChoice,
    available_iphone,
    ios_target,
    web_environment,
    web_target,
)
from lumon.errors import PreflightError

SIMULATOR_NAME = "Lumon Auto Test"
_WEB_STARTUP_TIMEOUT = 120


@dataclass(frozen=True, slots=True)
class Recording:
    screen: Screen
    path: Path
    started: float
    login: PlatformLogin | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class WebBuild:
    browser: Browser
    start_url: str
    setup: tuple[TargetSetup, ...]
    environment: TestEnvironment
    deployed: bool = False


@dataclass(frozen=True, slots=True)
class IosBuild:
    app: Path
    bundle_id: str
    udid: str
    setup: tuple[TargetSetup, ...] = ()
    login_selection: tuple[str, PlatformEnvironment] | None = None


@dataclass(frozen=True, slots=True)
class IosRecording:
    build: IosBuild
    path: Path
    started: float
    app_pid: int | None = None
    visual_evidence: bool = True
    login: PlatformLogin | None = field(default=None, repr=False)

    async def scoped_screen(self) -> IosScreen:
        if self.app_pid is None:
            raise PreflightError("The simulator did not return the iOS test app process.")
        computer = await prepare_ios_computer_use(self.build.udid)
        return IosScreen(computer, self.app_pid, self.path.parent)

    async def capture_png(self) -> bytes:
        with TemporaryDirectory(prefix="lumon-ios-screen-", dir=self.path.parent) as directory:
            image = Path(directory) / "screen.png"
            await command(
                ("xcrun", "simctl", "io", self.build.udid, "screenshot", str(image)),
                label="Capture the Auto Test simulator",
            )
            with image.open("rb") as stream:
                return validated_png(stream.read(MAX_PNG_BYTES + 1))


@dataclass(frozen=True, slots=True)
class _SimulatorApp:
    path: Path
    bundle_id: str
    version: str


@dataclass(frozen=True, slots=True)
class SelectedEnvironment:
    platform: Platform
    target: str | None
    name: str | None
    kind: TestEnvironment | None


class TestRuntime:
    def __init__(
        self,
        settings: AutoTestSettings,
        sources: Sources,
        directory: Path,
        stack: AsyncExitStack,
        *,
        log: RunLog | None = None,
        redactor: TestRedactor | None = None,
    ) -> None:
        self.settings = settings
        self.sources = sources
        self.directory = directory
        self.stack = stack
        self.log = log
        self.redactor = redactor or TestRedactor.from_settings(settings, os.environ)
        self.webs: dict[str, WebBuild] = {}
        self._web_choices: dict[str, tuple[PlatformEnvironment | None, WebChoice | None, str]] = {}
        self._default_web: str | None = None
        self._browser: Browser | None = None
        self.ios_builds: dict[str | None, IosBuild] = {}
        self._started_ios: set[str] = set()
        self._ios_choices: dict[
            str | None, tuple[str, PlatformEnvironment | None, IosChoice | None, str]
        ] = {}

    @property
    def web(self) -> WebBuild | None:
        return next(iter(self.webs.values()), None)

    async def build(
        self,
        platform: Platform,
        *,
        choice: WebChoice | IosEnvironmentChoice | None = None,
        target_name: str | None = None,
    ) -> str:
        if platform == "web":
            return await self._prepare_web(
                choice if isinstance(choice, WebChoice) else None, target_name=target_name
            )
        return await self._prepare_ios(
            choice if isinstance(choice, IosEnvironmentChoice) else None, target_name=target_name
        )

    async def _prepare_web(self, choice: WebChoice | None, *, target_name: str | None) -> str:
        selection = select_web_environment(self.settings, choice, target_name=target_name)
        profile, environment = selection or (None, None)
        key = profile.name if profile is not None else "web"
        configured = bool(environment and (environment.app_url or environment.startup_command))
        local = (
            choice.model_copy(update={"target": None, "environment_name": None})
            if choice is not None and not configured
            else None
        )
        previous = self._web_choices.get(key)
        if previous is not None:
            if (environment, local) != previous[:2]:
                raise PreflightError("A Web platform cannot use two builds in the same run.")
            identity = previous[2]
        else:
            if profile is not None and environment is not None and configured:
                build, identity = await self._configured_web(profile, environment)
            else:
                build, identity = await self._prepare_local_web(local, profile, environment)
            self.webs[key] = build
            self._web_choices[key] = (environment, local, identity)
        if target_name is None:
            self._default_web = key
        return identity

    async def _prepare_local_web(
        self,
        choice: WebChoice | None,
        profile: PlatformProfile | None,
        environment: PlatformEnvironment | None,
    ) -> tuple[WebBuild, str]:
        target = self.settings.web
        if target is not None and profile is not None and target.repository != profile.repository:
            target = None
        if (
            target is not None
            and environment is not None
            and web_environment(target) != environment.kind
        ):
            target = None
        if choice is None and target is None:
            raise PreflightError("The Agent did not find a supported web build target.")
        configured = choice or target
        assert configured is not None
        source = await self.sources.pin(configured.repository)
        if choice is not None:
            target = web_target(
                choice,
                source.path,
                configured_environment=environment.kind if environment is not None else None,
            )
        assert target is not None
        if environment is not None and environment.setup:
            target = target.model_copy(update={"setup": environment.setup})
        web_environment(target)
        self.directory.mkdir(parents=True, exist_ok=True)
        destination = Path(mkdtemp(prefix="web-", dir=self.directory)) / "source"
        checkout = await source.copy_for_build(destination)
        directory = _inside(checkout, target.directory)
        await self._build_steps("web", target, directory)
        return await self._build_web(target, directory, source.revision.sha)

    async def _prepare_ios(
        self, choice: IosEnvironmentChoice | None, *, target_name: str | None
    ) -> str:
        profile, environment = select_ios_environment(
            self.settings, choice, target_name=target_name
        ) or (None, None)
        configured = profile or choice or self.settings.ios
        if configured is None:
            raise PreflightError("Select a configured iOS platform or an Xcode project.")
        legacy = self.settings.ios
        if legacy is not None and legacy.repository != configured.repository:
            legacy = None
        xcode = None
        if not (legacy or (environment and environment.build_command)) and isinstance(
            choice, IosChoice
        ):
            xcode = choice.model_copy(update={"target": None, "environment_name": None})
        selection = (configured.repository, environment, xcode)
        previous = self._ios_choices.get(target_name)
        if previous is not None:
            if selection != previous[:3]:
                raise PreflightError("An iOS platform cannot use two builds in the same run.")
            return previous[3]
        build, identity = await self._build_ios(configured.repository, environment, legacy, xcode)
        setup = environment.setup if environment is not None else ()
        login_selection = (profile.name, environment) if profile and environment else None
        build = replace(
            build, setup=setup or (legacy.setup if legacy else ()), login_selection=login_selection
        )
        self.ios_builds[target_name] = build
        self._ios_choices[target_name] = (*selection, identity)
        return identity

    async def _build_steps(
        self, platform: Platform, target: WebTarget | IosTarget, directory: Path
    ) -> None:
        for number, arguments in enumerate(target.build, 1):
            await command(
                arguments,
                label=f"{platform} build step {number}",
                cwd=directory,
                timeout=1800,
                log=self.log,
            )

    async def _build_web(self, target: WebTarget, checkout: Path, sha: str) -> tuple[WebBuild, str]:
        environment = web_environment(target)
        output = _inside(checkout, target.output)
        if not (output / "index.html").is_file():
            raise PreflightError("The Web build did not produce an index.html file.")
        address = await self.stack.enter_async_context(_serve(output, target.base_path))
        browser = await self._chromium()
        build = WebBuild(browser, address + target.start_path, target.setup, environment)
        return build, f"{target.repository}@{sha} · {environment} · Chromium {browser.version}"

    async def _configured_web(
        self, profile: PlatformProfile, env: PlatformEnvironment
    ) -> tuple[WebBuild, str]:
        if env.startup_command:
            return await self._start_web(profile, env)
        app_origin = origin(env.app_url)
        browser = await self._chromium()
        build = WebBuild(browser, env.app_url, env.setup, env.kind, deployed=True)
        return build, f"{profile.name} · {env.name} · {app_origin} · Chromium {browser.version}"

    async def _start_web(
        self, profile: PlatformProfile, env: PlatformEnvironment
    ) -> tuple[WebBuild, str]:
        if not env.app_url:
            raise PreflightError("Set an App URL for the Web startup command.")
        source = await self.sources.pin(profile.repository)
        output = ProcessOutput(self.log, redact=self.redactor)
        if self.log is not None:
            self.log.append(f"Start {profile.name} · {env.name} at {source.revision.sha}\n")
        try:
            async with AsyncExitStack() as provision:
                checkout = await provision.enter_async_context(self.sources.build_worktree(source))
                process = await provision.enter_async_context(
                    owned_process(
                        ("/bin/sh", "-c", env.startup_command),
                        cwd=checkout,
                        environment=build_environment(),
                        output=output,
                    )
                )
                await _wait_for_web(env.app_url, process)
                browser = await self._chromium()
                self.stack.push_async_exit(provision.pop_all())
        except PreflightError as exc:
            raise PreflightError(output.detail(str(exc))) from exc
        build = WebBuild(browser, env.app_url, env.setup, env.kind)
        return (
            build,
            f"{profile.repository}@{source.revision.sha} · {env.name} · Chromium {browser.version}",
        )

    async def _chromium(self) -> Browser:
        if self._browser is None:
            self._browser = await self.stack.enter_async_context(
                local_chromium(redact=self.redactor)
            )
        return self._browser

    async def _build_ios(
        self,
        repository: str,
        environment: PlatformEnvironment | None,
        legacy: IosTarget | None,
        choice: IosChoice | None,
    ) -> tuple[IosBuild, str]:
        custom = environment if environment and environment.build_command else None
        if custom is None and legacy is None and choice is None:
            raise PreflightError("Select a shared Xcode scheme or set an iOS build command.")
        source = await self.sources.pin(repository)
        self.directory.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix="ios-", dir=self.directory))
        checkout = await source.copy_for_build(directory / "source")
        if custom is not None:
            app = await self._custom_ios(custom, checkout)
            device_type, runtime = await available_iphone()
        else:
            target = legacy
            if target is None:
                assert choice is not None
                target = await ios_target(choice, source.path)
            device_type, runtime = target.device_type, target.runtime
            await self._build_steps("ios", target, checkout)
            app = await self._xcode_ios(target, checkout, directory / "derived-data")
        async with AsyncExitStack() as provision:
            udid = await provision.enter_async_context(_simulator(device_type, runtime))
            build = IosBuild(app.path, app.bundle_id, udid)
            await _install_ios(build, self.log)
            self.stack.push_async_exit(provision.pop_all())
        identity = f"{repository}@{source.revision.sha} · {app.bundle_id} {app.version} · {runtime}"
        return build, identity

    async def _custom_ios(self, environment: PlatformEnvironment, checkout: Path) -> _SimulatorApp:
        await command(
            ("/bin/zsh", "-fc", environment.build_command),
            label="Custom iOS simulator build",
            cwd=checkout,
            timeout=1800,
            log=self.log,
            redact=self.redactor,
        )
        if environment.app_path:
            app = _inside(checkout, environment.app_path)
            return _verify_app(app, _app_info(app), environment.bundle_id)
        app, info = _find_simulator_app(checkout)
        return _verify_app(app, info, environment.bundle_id)

    async def _xcode_ios(self, target: IosTarget, checkout: Path, products: Path) -> _SimulatorApp:
        project = _inside(checkout, target.project)
        if not project.is_dir():
            raise PreflightError("The configured Xcode project is unavailable after preparation.")
        project_flag = "-workspace" if project.suffix == ".xcworkspace" else "-project"
        await command(
            (
                "xcodebuild",
                project_flag,
                str(project),
                "-scheme",
                target.scheme,
                "-configuration",
                target.configuration,
                "-sdk",
                "iphonesimulator",
                "-destination",
                "generic/platform=iOS Simulator",
                "-derivedDataPath",
                str(products),
                "CODE_SIGNING_ALLOWED=NO",
                "build",
            ),
            label="Xcode simulator build",
            cwd=checkout,
            timeout=1800,
            log=self.log,
        )
        app = _inside(
            products, f"Build/Products/{target.configuration}-iphonesimulator/{target.app}"
        )
        return _verify_app(app, _app_info(app), target.bundle_id)

    def selected_webs(self, targets: tuple[PlatformTarget, ...]) -> tuple[WebBuild, ...]:
        builds: list[WebBuild] = []
        for platform, name in targets:
            key = name if name is not None else self._default_web
            if platform == "web" and key in self.webs:
                builds.append(self.webs[key])
        return tuple(builds)

    def selected_environments(
        self, targets: tuple[PlatformTarget, ...]
    ) -> tuple[SelectedEnvironment, ...]:
        selected: list[SelectedEnvironment] = []
        for platform, target in targets:
            if platform == "web":
                key = self._web_key(target)
                environment = self._web_choices[key][0]
                kind = self.webs[key].environment
            else:
                build = self.ios_builds.get(target)
                if build is None:
                    raise PreflightError("The selected iOS QA build is unavailable.")
                environment = build.login_selection[1] if build.login_selection else None
                kind = environment.kind if environment else None
                if kind is None and self.settings.ios is not None:
                    kind = ios_environment(self.settings.ios)
            selected.append(
                SelectedEnvironment(
                    platform, target, environment.name if environment else None, kind
                )
            )
        return tuple(selected)

    def _web_key(self, target_name: str | None) -> str:
        key = target_name if target_name is not None else self._default_web
        if key is None or key not in self.webs:
            raise PreflightError("The selected Web QA build is unavailable.")
        return key

    async def verify_backends(
        self, repositories: tuple[str, ...], *, targets: tuple[PlatformTarget, ...] | None = None
    ) -> None:
        webs = tuple(self.webs.values()) if targets is None else self.selected_webs(targets)
        if any(build.deployed for build in webs):
            repositories = (
                *repositories,
                *(backend.repository for backend in self.settings.backends),
            )
        if not repositories:
            return
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            for repository in dict.fromkeys(repositories):
                urls = tuple(
                    backend.version_url
                    for backend in self.settings.backends
                    if backend.repository == repository
                )
                if not urls:
                    raise PreflightError(
                        f"Set a version probe for {repository} in the Auto Test settings."
                    )
                source = await self.sources.pin(repository)
                for url in dict.fromkeys(urls):
                    await _verify_backend(client, url, repository, source.revision.sha)

    @asynccontextmanager
    async def record(
        self,
        platform: Platform,
        path: Path,
        *,
        target_name: str | None = None,
        login_account: str | None = None,
    ) -> AsyncGenerator[Recording | IosRecording]:
        if platform == "web":
            key = self._web_key(target_name)
            web = self.webs[key]
            environment = self._web_choices[key][0]
            selection = (key, environment) if environment is not None else None
            login = platform_login(self.settings, platform, selection, web.setup, login_account)
            async with _web_recording(
                replace(web, setup=login.setup),
                path,
                redactor=self.redactor,
                log=self.log,
                credentials=login.credentials,
            ) as recording:
                yield replace(recording, login=login)
        else:
            build = self.ios_builds.get(target_name)
            if build is None:
                raise PreflightError("The selected iOS build is unavailable.")
            reinstall = build.udid in self._started_ios
            self._started_ios.add(build.udid)
            login = platform_login(
                self.settings, platform, build.login_selection, build.setup, login_account
            )
            async with _ios_recording(
                build,
                path,
                reinstall=reinstall,
                log=self.log,
                setup=login.setup,
                credentials=login.credentials,
                record_visuals=not login.has_password,
            ) as recording:
                yield replace(recording, login=login)


async def _wait_for_web(url: str, process: asyncio.subprocess.Process) -> None:
    probe = asyncio.create_task(_probe_web(url))
    try:
        async with asyncio.timeout(_WEB_STARTUP_TIMEOUT):
            while process.returncode is None:
                finished, _ = await asyncio.wait((probe,), timeout=0.25)
                if finished and process.returncode is None:
                    await probe
                    return
    except TimeoutError as exc:
        raise PreflightError("Web startup timed out waiting for the App URL.") from exc
    finally:
        probe.cancel()
        await asyncio.gather(probe, return_exceptions=True)
    raise PreflightError(
        f"Web startup exited before the App URL was ready (exit {process.returncode})."
    )


async def _probe_web(url: str) -> None:
    async with httpx.AsyncClient(timeout=1, follow_redirects=False, trust_env=False) as client:
        while True:
            try:
                async with client.stream("GET", url) as response:
                    if 200 <= response.status_code < 400:
                        return
            except httpx.RequestError:
                pass
            await asyncio.sleep(0.25)


async def _verify_backend(
    client: httpx.AsyncClient, url: str, repository: str, revision: str
) -> None:
    try:
        response = await client.get(url)
        response.raise_for_status()
        value: object = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PreflightError(f"Unable to verify the QA deployment for {repository}.") from exc
    if not isinstance(value, dict) or cast(dict[str, object], value).get("revision") != revision:
        raise PreflightError(
            f"The QA deployment for {repository} does not match the pinned revision."
        )


@asynccontextmanager
async def _web_recording(
    build: WebBuild,
    path: Path,
    *,
    redactor: TestRedactor,
    log: RunLog | None,
    credentials: Mapping[str, str] | None = None,
) -> AsyncGenerator[Recording]:
    context = await build.browser.new_context(
        viewport={"width": 1280, "height": 800},
        device_scale_factor=1,
        accept_downloads=False,
    )
    try:
        page = await context.new_page()
        screen = WebScreen(page, redactor=redactor, secret_selectors=_fill_selectors(build.setup))
        if log is not None:
            log.append(f"Start Chromium session for {origin(build.start_url)}\n")
            page.on("console", partial(_log_console, log=log))
        await page.goto(build.start_url, wait_until="domcontentloaded", timeout=25000)
        await screen.setup(build.setup, credentials=credentials)
        await page.screencast.start(path=path, size={"width": 1280, "height": 800})
        try:
            yield Recording(screen, path, time.monotonic())
        finally:
            await page.screencast.stop()
    finally:
        await context.close()


def _fill_selectors(setup: tuple[TargetSetup, ...]) -> tuple[str, ...]:
    return tuple(step.selector for step in setup if step.action == "fill")


def _log_console(message: ConsoleMessage, *, log: RunLog) -> None:
    if message.type in {"warning", "error"}:
        log.append(f"Chromium {message.type}: {message.text}\n")


@asynccontextmanager
async def _ios_recording(
    build: IosBuild,
    path: Path,
    *,
    reinstall: bool,
    log: RunLog | None,
    setup: tuple[TargetSetup, ...] = (),
    credentials: Mapping[str, str] | None = None,
    record_visuals: bool = True,
) -> AsyncGenerator[IosRecording]:
    try:
        await command(
            ("xcrun", "simctl", "terminate", build.udid, build.bundle_id),
            label="Stop the prior iOS test app",
        )
    except PreflightError:
        # simctl exits with an error when the app is not running.
        pass
    if reinstall:
        await command(
            ("xcrun", "simctl", "uninstall", build.udid, build.bundle_id),
            label="Remove prior iOS app data",
            log=log,
        )
        await _install_ios(build, log)
    launch = await command(
        ("xcrun", "simctl", "launch", build.udid, build.bundle_id),
        label="Launch the iOS test app",
        read=True,
        log=log,
    )
    match = re.fullmatch(rf"{re.escape(build.bundle_id)}: ([1-9][0-9]*)", launch.decode().strip())
    app_pid = int(match[1]) if match else None
    await command(
        ("open", "-a", "Simulator", "--args", "-CurrentDeviceUDID", build.udid),
        label="Open the Auto Test simulator window",
        log=log,
    )
    if setup:
        login = await IosRecording(build, path, time.monotonic(), app_pid).scoped_screen()
        await login.setup(setup, credentials=credentials)
    # simctl captures raw frames, which can include a password reveal or key preview.
    if not record_visuals:
        if log is not None:
            log.append("iOS visual evidence withheld for password entry.\n")
        yield IosRecording(build, path, time.monotonic(), app_pid, visual_evidence=False)
        return
    async with owned_process(
        ("xcrun", "simctl", "io", build.udid, "recordVideo", "--codec=h264", str(path)),
        stop_signal=signal.SIGINT,
        environment=build_environment(),
        output=ProcessOutput(log) if log is not None else None,
    ) as recorder:
        await asyncio.sleep(1)
        if recorder.returncode is not None:
            raise PreflightError("The iOS screen recorder could not start.")
        yield IosRecording(build, path, time.monotonic(), app_pid)


async def _install_ios(build: IosBuild, log: RunLog | None) -> None:
    await command(
        ("xcrun", "simctl", "install", build.udid, str(build.app)),
        label="Install the iOS test app",
        log=log,
    )


@asynccontextmanager
async def _simulator(device_type: str, runtime: str) -> AsyncGenerator[str]:
    raw = await command(
        ("xcrun", "simctl", "create", SIMULATOR_NAME, device_type, runtime),
        label="Create the Auto Test simulator",
        read=True,
    )
    try:
        udid = str(UUID(raw.decode().strip()))
    except ValueError as exc:
        raise PreflightError("Xcode did not return the Auto Test simulator ID.") from exc
    try:
        await command(
            ("xcrun", "simctl", "bootstatus", udid, "-b"),
            label="Boot the Auto Test simulator",
            timeout=240,
        )
        yield udid
    finally:
        for action in ("shutdown", "delete"):
            try:
                await command(
                    ("xcrun", "simctl", action, udid), label="Clean up the Auto Test simulator"
                )
            except PreflightError:
                continue


class _WebHandler(SimpleHTTPRequestHandler):
    base_path = ""

    def translate_path(self, path: str) -> str:
        root = Path(self.directory).resolve()
        request_path = urlsplit(path).path
        if self.base_path and not (
            request_path == self.base_path or request_path.startswith(self.base_path + "/")
        ):
            return str(root / ".unavailable")
        relative = request_path.removeprefix(self.base_path)
        candidate = Path(super().translate_path(relative))
        resolved = candidate.resolve()
        if not resolved.is_relative_to(root) or any(
            part.startswith(".") for part in resolved.relative_to(root).parts
        ):
            return str(root / ".unavailable")
        if candidate.is_dir() or (not candidate.exists() and not Path(relative).suffix):
            return str(root / "index.html")
        return str(resolved)

    def log_message(self, format: str, *args: object) -> None:
        pass


@asynccontextmanager
async def _serve(directory: Path, base: str = "/") -> AsyncGenerator[str]:
    class MountedHandler(_WebHandler):
        base_path = base.rstrip("/")

    with ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(MountedHandler, directory=str(directory))
    ) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            await asyncio.to_thread(server.shutdown)
            thread.join()


def _inside(root: Path, relative: str) -> Path:
    try:
        candidate = (root / relative).resolve()
    except RuntimeError as exc:
        raise PreflightError("An Auto Test build path contains a symlink loop.") from exc
    if not candidate.is_relative_to(root.resolve()):
        raise PreflightError("An Auto Test build path escaped the run directory.")
    return candidate


def _app_info(app: Path) -> dict[str, object]:
    if app.suffix != ".app" or not app.is_dir():
        raise PreflightError("The iOS build did not produce the specified .app directory.")
    info_path = _inside(app, "Info.plist")
    if not info_path.is_file():
        raise PreflightError("The built .app has no readable Info.plist.")
    try:
        with info_path.open("rb") as stream:
            info: object = plistlib.load(stream)
    except (ValueError, OSError, ExpatError) as exc:
        raise PreflightError("The built .app has no readable Info.plist.") from exc
    if not isinstance(info, dict):
        raise PreflightError("The built .app has an invalid Info.plist.")
    return cast(dict[str, object], info)


def _find_simulator_app(checkout: Path) -> tuple[Path, dict[str, object]]:
    ignored = {".git", "node_modules", "Pods", "vendor", "SourcePackages", "Index.noindex"}
    match: tuple[Path, dict[str, object]] | None = None
    for directory, names, _ in checkout.walk():
        apps = [directory / name for name in names if name.endswith(".app")]
        names[:] = [name for name in names if name not in ignored and not name.endswith(".app")]
        for app in apps:
            try:
                info = _app_info(app)
            except PreflightError:
                continue
            if info.get("DTPlatformName") != "iphonesimulator":
                continue
            if match is not None:
                raise PreflightError("The build produced multiple simulator apps. Set app_path.")
            match = (app, info)
    if match is None:
        raise PreflightError(
            "No simulator .app was found in the source copy. Build for iphonesimulator "
            "and check app_path."
        )
    return match


def _verify_app(app: Path, info: dict[str, object], expected_bundle: str) -> _SimulatorApp:
    if info.get("DTPlatformName") != "iphonesimulator":
        raise PreflightError("The built .app must use the iphonesimulator SDK.")
    bundle_id = info.get("CFBundleIdentifier")
    if not isinstance(bundle_id, str) or not re.fullmatch(IDENTIFIER_PATTERN, bundle_id):
        raise PreflightError("Set a valid CFBundleIdentifier in the built .app Info.plist.")
    if expected_bundle and bundle_id != expected_bundle:
        raise PreflightError("The built .app bundle ID does not match the configured bundle ID.")
    version = f"{info.get('CFBundleShortVersionString', '?')} ({info.get('CFBundleVersion', '?')})"
    return _SimulatorApp(app, bundle_id, version)
