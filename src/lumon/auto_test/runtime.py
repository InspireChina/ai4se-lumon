"""Build and run local Web, iOS and Android acceptance-test targets."""

from __future__ import annotations

import asyncio
import os
import plistlib
import re
import shutil
import signal
import time
from collections.abc import AsyncGenerator, Mapping, Sequence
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

from lumon.auto_test.android import android_emulator, android_sdk, verify_apk
from lumon.auto_test.android_screen import (
    AndroidBuild,
    AndroidRecording,
    android_recording,
    android_video,
)
from lumon.auto_test.artifacts import Mobile, fetch_build
from lumon.auto_test.build_recovery import BuildAdvisor, BuildRecovery
from lumon.auto_test.config import (
    BUILD_TIMEOUT_SECONDS,
    IDENTIFIER_PATTERN,
    AutoTestSettings,
    IosTarget,
    LoginProfile,
    Platform,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
    TargetSetup,
    TestEnvironment,
    WebTarget,
)
from lumon.auto_test.diagnostics import RunLog, TestRedactor
from lumon.auto_test.drivers import origin
from lumon.auto_test.ios_computer import IosScreen, prepare_ios_computer_use, simulator_png
from lumon.auto_test.ios_host import IosHost, simulator_host
from lumon.auto_test.ios_preview import IosPreview
from lumon.auto_test.ios_recovery import SIMULATOR_NAME as SIMULATOR_NAME
from lumon.auto_test.ios_recovery import ScreenUnavailable, restart_preview_device
from lumon.auto_test.isolation import chromium_host, local_chromium
from lumon.auto_test.model import PlatformTarget
from lumon.auto_test.platforms import (
    PlatformLogin,
    ios_environment,
    platform_login,
    select_android_environment,
    select_ios_environment,
    select_web_environment,
)
from lumon.auto_test.probes import backend_probes
from lumon.auto_test.process import (
    CommandFailed,
    ProcessOutput,
    build_environment,
    command,
    owned_process,
)
from lumon.auto_test.sources import Sources
from lumon.auto_test.targets import (
    IosChoice,
    IosEnvironmentChoice,
    MobileEnvironmentChoice,
    WebChoice,
    available_iphone,
    ios_target,
    web_environment,
    web_target,
)
from lumon.auto_test.web_computer import WebWindow
from lumon.auto_test.web_mock import LoginRoutes, WebMock
from lumon.auto_test.web_startup import check_startup_url, prepare_startup, wait_for_web
from lumon.errors import PreflightError

_WEB_STARTUP_TIMEOUT = 120


@dataclass(frozen=True, slots=True)
class Recording:
    window: WebWindow
    path: Path
    started: float
    login: PlatformLogin | None = field(default=None, repr=False)
    visual_evidence: bool = True

    async def capture_png(self) -> bytes:
        return await self.window.capture_png()


@dataclass(frozen=True, slots=True)
class WebBuild:
    browser: Browser
    start_url: str
    setup: tuple[TargetSetup, ...]
    environment: TestEnvironment
    deployed: bool = False
    repository: str | None = None
    mock: WebMock | None = None
    login_routes: LoginRoutes = field(default_factory=LoginRoutes, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class IosBuild:
    app: Path
    bundle_id: str
    udid: str
    setup: tuple[TargetSetup, ...] = ()
    login_selection: tuple[str, PlatformEnvironment] | None = None
    automatic_runtime: str | None = None


@dataclass(slots=True)
class IosRecording:
    build: IosBuild
    path: Path
    started: float
    app_pid: int | None = None
    visual_evidence: bool = True
    host: IosHost = IosHost.SIMULATOR
    login: PlatformLogin | None = field(default=None, repr=False)
    preview_documents: Path | None = None
    preview: tuple[IosScreen, bytes] | None = field(default=None, repr=False)
    log: RunLog | None = field(default=None, repr=False)
    other_account_used: bool = False
    link_origins: tuple[str, ...] = ()
    preserved: bool = False
    login_started: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)

    async def scoped_screen(self) -> IosScreen:
        if self.app_pid is None:
            raise PreflightError("The simulator did not return the iOS test app process.")
        computer = await prepare_ios_computer_use(self.build.udid)
        return IosScreen(computer, self.app_pid, self.path.parent, host=self.host, log=self.log)

    async def capture_png(self) -> bytes:
        return await simulator_png(self.build.udid, self.path.parent)

    async def relaunch(self) -> None:
        self.app_pid = await _launch_ios(self.build, self.log)
        screen = await self.scoped_screen()
        await screen.require_target()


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
        advise_build: BuildAdvisor | None = None,
    ) -> None:
        self.advise_build = advise_build
        self.settings = settings
        self.sources = sources
        self.directory = directory
        self.stack = stack
        self.log = log
        self.redactor = redactor or TestRedactor.from_settings(settings, os.environ)
        self.deployment_checks: dict[tuple[str, TestEnvironment], str | None] = {}
        self.webs: dict[str, WebBuild] = {}
        self._web_choices: dict[str, tuple[PlatformEnvironment | None, WebChoice | None, str]] = {}
        self._default_web: str | None = None
        self._browser: Browser | None = None
        self.android_builds: dict[str | None, AndroidBuild] = {}
        self.ios_builds: dict[str | None, IosBuild] = {}
        # Missing means newly installed. None means used but unsafe to resume.
        self._previous_ios: dict[str, tuple[IosBuild, str | None] | None] = {}
        self._ios_choices: dict[
            str | None, tuple[str, PlatformEnvironment | None, IosChoice | None, str]
        ] = {}

    def lookup_username(self, account: LoginProfile) -> str:
        # Resolve only the selected username. Never pass login variables or passwords.
        if isinstance(account, SavedLoginProfile):
            username = account.username
        else:
            username = os.environ.get(account.username_variable, "")
        if not username or any(secret in username for secret in self.redactor.passwords if secret):
            raise PreflightError("The selected QA username is unavailable for lookup.")
        return username

    @property
    def web(self) -> WebBuild | None:
        return next(iter(self.webs.values()), None)

    async def build(
        self,
        platform: Platform,
        *,
        choice: WebChoice | MobileEnvironmentChoice | None = None,
        target_name: str | None = None,
    ) -> str:
        if platform == "web":
            return await self._prepare_web(
                choice if isinstance(choice, WebChoice) else None, target_name=target_name
            )
        if platform == "android":
            return await self._prepare_android(
                choice if isinstance(choice, MobileEnvironmentChoice) else None,
                target_name=target_name,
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

    async def _download(
        self, repository: str, platform: Mobile, env: PlatformEnvironment, checkout: Path
    ) -> str:
        assert env.fetch_url
        record = next((r for r in self.sources.registered() if r.name == repository), None)
        if not record:
            raise PreflightError("Select a registered repository for the mobile build.")
        source = self.sources.pinned.get(repository)
        pinned = source.revision.sha if source else ""
        if self.log:
            self.log.append(f"Check {platform} artifact for {repository} ({record.branch})\n")
        cache = Path.home() / ".cache" / "lumon" / "mobile"
        return await fetch_build(env.fetch_url, record, platform, checkout, cache, pinned)

    async def _prepare_android(
        self, choice: MobileEnvironmentChoice | None, *, target_name: str | None
    ) -> str:
        selection = select_android_environment(self.settings, choice, target_name=target_name)
        if selection is None:
            raise PreflightError("Select a configured Android platform and build command.")
        profile, environment = selection
        previous = self.android_builds.get(profile.name)
        if previous is not None:
            if previous.environment != environment:
                raise PreflightError("An Android platform cannot use two builds in the same run.")
            self.android_builds[target_name] = previous
            return previous.identity
        sdk = android_sdk(build_environment())
        self.directory.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix="android-", dir=self.directory))
        checkout = directory / "source"
        if environment.fetch_url:
            revision = await self._download(profile.repository, "android", environment, checkout)
        else:
            source = await self.sources.pin(profile.repository)
            revision = source.revision.sha
            checkout = await source.copy_for_build(checkout)
            shell = ("/bin/zsh", "-fc") if Path("/bin/zsh").exists() else ("/bin/sh", "-c")
            await self._build_command(
                (*shell, environment.build_command),
                label="Custom Android APK build",
                cwd=checkout,
            )
        app = await verify_apk(sdk, checkout)
        async with AsyncExitStack() as provision:
            device = await provision.enter_async_context(android_emulator(sdk, directory))
            await device.install(app)
            self.stack.push_async_exit(provision.pop_all())
        identity = (
            f"{profile.repository}@{revision} · {app.package} {app.version}"
            f" · {sdk.image.parents[1].name}"
        )
        build = AndroidBuild(app, device, profile.name, environment, identity)
        self.android_builds[target_name] = self.android_builds[profile.name] = build
        return identity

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
        if legacy is not None and (
            legacy.repository != configured.repository
            or (environment is not None and ios_environment(legacy) != environment.kind)
        ):
            legacy = None
        xcode = None
        if not (
            legacy or (environment and (environment.build_command or environment.fetch_url))
        ) and isinstance(choice, IosChoice):
            xcode = choice.model_copy(update={"target": None, "environment_name": None})
        if (
            environment is not None
            and not (environment.build_command or environment.fetch_url)
            and legacy is None
        ):
            if xcode is None or ios_environment(xcode) != environment.kind:
                raise PreflightError(
                    f"No verified iOS build for {environment.name}. Set its build command "
                    "or select a shared scheme for this environment."
                )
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
        if environment is not None:
            identity = f"{identity} · {environment.name}"
        self.ios_builds[target_name] = build
        self._ios_choices[target_name] = (*selection, identity)
        return identity

    async def retry_ios_runtime(self, target: str | None) -> str | None:
        """Try the same build once on another installed runtime if none was pinned."""
        build = self.ios_builds.get(target)
        if not build or not build.automatic_runtime or target not in self._ios_choices:
            return None
        try:
            device, runtime = await available_iphone(exclude_runtime=build.automatic_runtime)
            async with AsyncExitStack() as provision:
                udid = await provision.enter_async_context(_simulator(device, runtime))
                alternative = replace(build, udid=udid, automatic_runtime=None)
                await _install_ios(alternative, self.log)
                self.stack.push_async_exit(provision.pop_all())
        except (PreflightError, TimeoutError, OSError):
            if self.log:
                self.log.append(
                    "No usable alternative iOS runtime. Retry on the original device.\n"
                )
            return None
        repo, environment, choice, identity = self._ios_choices[target]
        self.ios_builds[target] = alternative
        identity = f"{identity} · Retry: {runtime}"
        self._ios_choices[target] = (repo, environment, choice, identity)
        if self.log:
            self.log.append(
                f"Retry the same iOS build on {runtime} instead of {build.automatic_runtime}.\n"
            )
        return identity

    async def _build_command(self, argv: Sequence[str], *, label: str, cwd: Path) -> None:
        recovery = BuildRecovery(self.directory, self.advise_build)
        async with asyncio.timeout(BUILD_TIMEOUT_SECONDS):
            while True:
                try:
                    await command(
                        argv,
                        label=label,
                        cwd=cwd,
                        timeout=BUILD_TIMEOUT_SECONDS,
                        log=self.log,
                        redact=self.redactor,
                        environment=recovery.environment,
                    )
                except CommandFailed as failure:
                    action = await recovery.recover(label, failure)
                    if action == "stop":
                        if self.log:
                            self.log.append(f"{label}: no further safe build retry.\n")
                        raise
                    if self.log:
                        self.log.append(f"{label}: retry {len(recovery.tried)} with {action}.\n")
                else:
                    if recovery.tried and self.log:
                        self.log.append(f"{label}: retry succeeded.\n")
                    return

    async def _build_steps(
        self, platform: Platform, target: WebTarget | IosTarget, directory: Path
    ) -> None:
        for number, arguments in enumerate(target.build, 1):
            await self._build_command(
                arguments,
                label=f"{platform} build step {number}",
                cwd=directory,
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
        build = WebBuild(
            browser, env.app_url, env.setup, env.kind, deployed=True, repository=profile.repository
        )
        return build, f"{profile.name} · {env.name} · {app_origin} · Chromium {browser.version}"

    async def _start_web(
        self, profile: PlatformProfile, env: PlatformEnvironment
    ) -> tuple[WebBuild, str]:
        check_startup_url(env)
        source = await self.sources.pin(profile.repository)
        output = ProcessOutput(self.log, redact=self.redactor)
        if self.log is not None:
            self.log.append(f"Start {profile.name} · {env.name} at {source.revision.sha}\n")
        try:
            async with AsyncExitStack() as provision:
                checkout = await provision.enter_async_context(self.sources.build_worktree(source))
                startup = prepare_startup(env, checkout)
                if startup.install:
                    await self._build_command(
                        startup.install,
                        label="Install locked Web dependencies",
                        cwd=checkout,
                    )
                if self.log is not None:
                    self.log.append(f"Local Web server: {origin(startup.url)}\n")
                process = await provision.enter_async_context(
                    owned_process(
                        startup.argv,
                        cwd=checkout,
                        environment={**build_environment(), **startup.environment},
                        output=output,
                    )
                )
                await wait_for_web(startup.url, process, timeout=_WEB_STARTUP_TIMEOUT)
                browser = await self._chromium()
                self.stack.push_async_exit(provision.pop_all())
        except PreflightError as exc:
            raise PreflightError(output.detail(str(exc))) from exc
        build = WebBuild(browser, startup.url, env.setup, env.kind)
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
        custom = (
            environment
            if environment and (environment.build_command or environment.fetch_url)
            else None
        )
        if custom is None and legacy is None and choice is None:
            raise PreflightError("Select a shared Xcode scheme or set an iOS build command.")
        self.directory.mkdir(parents=True, exist_ok=True)
        directory = Path(mkdtemp(prefix="ios-", dir=self.directory))
        checkout = directory / "source"
        source = None
        if custom and custom.fetch_url:
            revision = await self._download(repository, "ios", custom, checkout)
        else:
            source = await self.sources.pin(repository)
            revision = source.revision.sha
            checkout = await source.copy_for_build(checkout)
        if custom and custom.fetch_url:
            product, info = _find_simulator_app(checkout)
            app = _verify_app(product, info, custom.bundle_id)
            device_type, runtime = await available_iphone()
        elif custom is not None:
            app = await self._custom_ios(custom, checkout)
            device_type, runtime = await available_iphone()
        else:
            target = legacy
            if target is None:
                assert choice is not None and source is not None
                target = await ios_target(choice, source.path)
            device_type, runtime = target.device_type, target.runtime
            await self._build_steps("ios", target, checkout)
            app = await self._xcode_ios(target, checkout, directory / "derived-data")
        async with AsyncExitStack() as provision:
            udid = await provision.enter_async_context(_simulator(device_type, runtime))
            build = IosBuild(
                app.path, app.bundle_id, udid, automatic_runtime=runtime if custom else None
            )
            await _install_ios(build, self.log)
            self.stack.push_async_exit(provision.pop_all())
        identity = f"{repository}@{revision} · {app.bundle_id} {app.version} · {runtime}"
        return build, identity

    async def _custom_ios(self, environment: PlatformEnvironment, checkout: Path) -> _SimulatorApp:
        await self._build_command(
            ("/bin/zsh", "-fc", environment.build_command),
            label="Custom iOS simulator build",
            cwd=checkout,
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
        await self._build_command(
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
            elif platform == "android":
                android = self.android_builds.get(target)
                if android is None:
                    raise PreflightError("The selected Android QA build is unavailable.")
                environment = android.environment
                kind = environment.kind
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

    @property
    def verified_deployments(self) -> frozenset[tuple[str, TestEnvironment]]:
        return frozenset(key for key, error in self.deployment_checks.items() if error is None)

    async def verify_backends(
        self, repositories: tuple[str, ...], *, targets: tuple[PlatformTarget, ...] | None = None
    ) -> None:
        webs = tuple(self.webs.values()) if targets is None else self.selected_webs(targets)
        if not repositories and not any(web.deployed for web in webs):
            return
        environments: set[TestEnvironment] = {web.environment for web in webs}
        if targets is not None and repositories:
            environments.update(
                env.kind for env in self.selected_environments(targets) if env.kind is not None
            )
        probes = backend_probes(
            self.settings, repositories, environments, verified=self.verified_deployments
        )
        for web in webs:
            if web.deployed and web.repository and web.repository not in repositories:
                probes.extend(
                    backend_probes(
                        self.settings, (web.repository,), {web.environment}, required=False
                    )
                )
        if not probes:
            return
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            for repository, url in dict.fromkeys(probes):
                source = await self.sources.pin(repository)
                await _verify_backend(client, url, repository, source.revision.sha)

    @asynccontextmanager
    async def record(
        self,
        platform: Platform,
        path: Path,
        *,
        target_name: str | None = None,
        login_account: str | None = None,
        mock: WebMock | IosPreview | None = None,
        ios_preserve_data: bool = False,
    ) -> AsyncGenerator[Recording | IosRecording | AndroidRecording]:
        if platform == "web":
            if isinstance(mock, IosPreview):
                raise PreflightError("An iOS preview cannot be used for Web.")
            key = self._web_key(target_name)
            web = self.webs[key]
            environment = self._web_choices[key][0]
            selection = (key, environment) if environment is not None else None
            login = platform_login(self.settings, platform, selection, web.setup, login_account)
            async with _web_recording(
                replace(web, setup=login.setup, mock=mock),
                path,
                redactor=self.redactor,
                log=self.log,
                credentials=login.credentials,
                login_reference=login.reference,
                login_username=next(
                    (account.username for key, account in login.accounts if key == login.reference),
                    None,
                ),
            ) as recording:
                yield replace(recording, login=login)
        elif platform == "android":
            android = self.android_builds.get(target_name)
            if android is None:
                raise PreflightError("The selected Android build is unavailable.")
            login = platform_login(
                self.settings, platform, (android.profile, android.environment), (), login_account
            )
            async with android_recording(android, path, login) as session:
                yield session
        else:
            async with self._record_ios(
                path, target_name, login_account, mock, preserve=ios_preserve_data
            ) as ios:
                yield ios

    @asynccontextmanager
    async def _record_ios(
        self,
        path: Path,
        target: str | None,
        account: str | None,
        mock: WebMock | IosPreview | None,
        *,
        preserve: bool,
    ) -> AsyncGenerator[IosRecording]:
        build = self.ios_builds.get(target)
        if build is None:
            raise PreflightError("The selected iOS build is unavailable.")
        reinstall = build.udid in self._previous_ios and not preserve
        previous = self._previous_ios.get(build.udid)
        if preserve and (mock or previous != (build, account)):
            raise PreflightError("No matching real iOS session to preserve for this account.")
        self._previous_ios[build.udid] = None
        if isinstance(mock, IosPreview):
            isolated = replace(build, app=await mock.copy_app(build.app))
            async with _ios_recording(
                isolated, path, reinstall=True, log=self.log, preview=True
            ) as recording:
                documents = await _preview_documents(build)
                recording.preview_documents = documents
                yield recording
                if not recording.preview or not recording.preview[0].preview_tapped:
                    raise PreflightError("No tap confirmed at the Open test record launcher.")
                mock.verify(documents)
            return
        login = platform_login(self.settings, "ios", build.login_selection, build.setup, account)
        async with _ios_recording(
            build,
            path,
            reinstall=reinstall,
            log=self.log,
            setup=() if preserve else login.setup,
            credentials=login.credentials,
            record_visuals=True,
        ) as recording:
            kind = self.selected_environments((("ios", target),))[0].kind
            recording.link_origins = self.settings.qa_environments.get(kind, ()) if kind else ()
            recording.login = login
            recording.preserved = preserve
            yield recording
        if not recording.other_account_used:
            self._previous_ios[build.udid] = (build, account)


async def _preview_documents(build: IosBuild) -> Path:
    container = await command(
        ("xcrun", "simctl", "get_app_container", build.udid, build.bundle_id, "data"),
        label="Find the isolated simulator app",
        read=True,
    )
    documents = Path(container.decode().strip()) / "Documents"
    if not documents.is_absolute() or documents.is_symlink() or not documents.is_dir():
        raise PreflightError("No isolated simulator documents directory.")
    return documents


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
    login_username: str | None = None,
    login_reference: str | None = None,
) -> AsyncGenerator[Recording]:
    mock = build.mock
    context = await build.browser.new_context(
        viewport={"width": 1280, "height": 800},
        device_scale_factor=1,
        accept_downloads=False,
        service_workers="block" if mock else "allow",
    )
    try:
        page = await context.new_page()
        on_username = None
        if mock is not None:
            confirmed = build.login_routes.lookup(login_reference) if login_reference else None
            await mock.install(
                context, build.start_url, login_username=login_username, confirmed=confirmed
            )
            on_username = mock.arm_login if login_username else None
        elif login_username and login_reference:
            observer = build.login_routes.observe(build.start_url, login_reference, login_username)
            page.on("response", observer.response)
            on_username = observer.arm_login
        window = WebWindow(
            page,
            chromium_host(build.browser),
            origin(build.start_url),
            redactor,
            _fill_selectors(build.setup),
            on_username=on_username,
            mock_entry=mock.entry if mock else "",
        )
        if log is not None:
            log.append(f"Start Chromium session for {origin(build.start_url)}\n")
            page.on("console", partial(_log_console, log=log))
        await page.goto(build.start_url, wait_until="domcontentloaded", timeout=25000)
        await window.setup(build.setup, credentials=credentials)
        await page.screencast.start(path=path, size={"width": 1280, "height": 800})
        try:
            yield Recording(window, path, time.monotonic())
            if mock is not None and not mock.used:
                if mock.login_error:
                    raise PreflightError(f"Mock login blocked. {mock.login_error}")
                raise PreflightError("The UI did not request the prepared mock API.")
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
    preview: bool = False,
) -> AsyncGenerator[IosRecording]:
    if reinstall:
        await command(
            ("xcrun", "simctl", "uninstall", build.udid, build.bundle_id),
            label="Remove prior iOS app data",
            log=log,
        )
        await _install_ios(build, log)
    app_pid = await _launch_ios(build, log)
    host, app = await simulator_host()
    await command(
        host.open_command(app, build.udid),
        label="Open the Auto Test simulator window",
        log=log,
    )
    recording = IosRecording(build, path, time.monotonic(), app_pid, host=host, log=log)
    if preview:
        await _start_preview(recording, app)
    elif setup:
        login = await recording.scoped_screen()
        await login.setup(setup, credentials=credentials)
    # simctl captures raw frames, which can include a password reveal or key preview.
    recording.visual_evidence = record_visuals
    if not record_visuals:
        if log is not None:
            log.append("iOS continuous recording disabled for password entry.\n")
        recording.started = time.monotonic()
        yield recording
        return
    async with _ios_video(build, path, log):
        recording.started = time.monotonic()
        yield recording


async def _launch_ios(build: IosBuild, log: RunLog | None) -> int:
    # One command handles both a stopped app and a running app without clearing its container.
    launch = await command(
        ("xcrun", "simctl", "launch", "--terminate-running-process", build.udid, build.bundle_id),
        label="Launch the iOS test app",
        read=True,
        log=log,
    )
    match = re.fullmatch(rf"{re.escape(build.bundle_id)}: ([1-9][0-9]*)", launch.decode().strip())
    if not match:
        raise PreflightError("The simulator did not confirm the iOS test app PID.")
    return int(match[1])


async def _start_preview(recording: IosRecording, app: Path) -> None:
    screen = await recording.scoped_screen()
    try:
        image = await screen.screenshot()
    except ScreenUnavailable as exc:
        if recording.log:
            recording.log.append(f"{exc} Restart the offline simulator once.\n")
        build = recording.build
        await restart_preview_device(build.udid, recording.log)
        recording.app_pid = await _launch_ios(build, recording.log)
        await command(
            recording.host.open_command(app, build.udid),
            label="Reopen the preview simulator",
            timeout=10,
        )
        screen = await recording.scoped_screen()
        image = await screen.screenshot()
    recording.preview = screen, image


@asynccontextmanager
async def _ios_video(build: IosBuild, path: Path, log: RunLog | None) -> AsyncGenerator[None]:
    async with owned_process(
        ("xcrun", "simctl", "io", build.udid, "recordVideo", "--codec=h264", str(path)),
        stop_signal=signal.SIGINT,
        environment=build_environment(),
        output=ProcessOutput(log) if log is not None else None,
    ) as recorder:
        await asyncio.sleep(1)
        if recorder.returncode is not None:
            raise PreflightError("The iOS screen recorder could not start.")
        yield


async def capture_stalled_launch(recording: IosRecording | AndroidRecording) -> None:
    # The agent turn has ended. No credential tool can run during this short clip.
    if isinstance(recording, IosRecording):
        encoder = shutil.which("ffmpeg")
        if encoder:
            await _sample_stalled_ios(recording, encoder)
            return
    video = (
        _ios_video(recording.build, recording.path, None)
        if isinstance(recording, IosRecording)
        else android_video(recording.build, recording.path)
    )
    async with video:
        await asyncio.sleep(3)


async def _sample_stalled_ios(recording: IosRecording, encoder: str) -> None:
    # simctl recordVideo can finish with a single frame if the screen never changes.
    with TemporaryDirectory(dir=recording.path.parent) as folder:
        started = time.monotonic()
        for index in range(3):
            await asyncio.sleep(max(0, started + index - time.monotonic()))
            (Path(folder) / f"{index}.png").write_bytes(await recording.capture_png())
        await command(
            (
                encoder,
                "-nostdin",
                "-v",
                "error",
                "-framerate",
                "1",
                "-i",
                "%d.png",
                "-vf",
                "scale=trunc(iw/2)*2:trunc(ih/2)*2,fps=15",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(recording.path.resolve()),
            ),
            cwd=Path(folder),
            label="Encode iOS startup observations",
        )


async def _install_ios(build: IosBuild, log: RunLog | None) -> None:
    await command(
        ("xcrun", "simctl", "install", build.udid, str(build.app)),
        label="Install the iOS test app",
        timeout=180,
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
        # AXe matches CoreSimulator's uppercase device identifiers literally.
        udid = str(UUID(raw.decode().strip())).upper()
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
                raise PreflightError(
                    "The build produced multiple simulator apps. Adjust the build command "
                    "to leave only one simulator .app in the source copy."
                )
            match = (app, info)
    if match is None:
        raise PreflightError(
            "No simulator .app was found in the source copy. Adjust the build command "
            "to build for iphonesimulator and write the .app inside the source copy."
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
