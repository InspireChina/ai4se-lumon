"""Report Auto Test prerequisites without claiming issues or starting a test."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Mapping
from pathlib import Path

from playwright.async_api import Error as PlaywrightError

from lumon.auto_test.android import android_sdk
from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import AutoTestSettings, SavedLoginProfile, TargetSetup
from lumon.auto_test.ios_host import simulator_host
from lumon.auto_test.isolation import chromium_host, local_chromium
from lumon.auto_test.model import PreflightCheck, PreflightReport
from lumon.auto_test.platforms import platform_profiles
from lumon.auto_test.process import command
from lumon.auto_test.targets import available_iphone
from lumon.auto_test.web_startup import check_startup_url
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import LumonError, PreflightError
from lumon.tools.twg_jira import verify_jira_connection
from lumon.workspace.settings import JiraSettings


async def inspect_preflight(
    settings: AutoTestSettings,
    *,
    codex: CodexTestRunner,
    repositories: frozenset[str],
    environment: Mapping[str, str],
    workspace: Path,
) -> PreflightReport:
    web = _web_check(settings, repositories)
    codex_check, jira, browser, ios, android, capabilities = await asyncio.gather(
        _codex_check(codex),
        _jira_check(settings),
        _browser_check(web, codex, workspace),
        _ios_check(settings, repositories, codex, workspace),
        _android_check(settings, repositories, environment),
        _capability_check(codex, workspace),
    )
    variables = {name: bool(environment.get(name)) for name in _credential_names(settings)}
    checks: list[PreflightCheck] = [codex_check, jira, web, browser, capabilities]
    if ios is not None:
        checks.append(ios)
    if android is not None:
        checks.append(android)
    if any(env.fetch_url for p in platform_profiles(settings) for env in p.environments):
        checks.append(
            _check(
                "Fetch URL",
                bool(shutil.which("curl")),
                "curl available. Build checked at run time.",
                "Install curl to download test builds.",
            )
        )
    if not settings.trigger_jql:
        checks.append(
            PreflightCheck(
                name="Trigger query",
                status="restricted",
                detail="Add JQL to use Run now or scheduling.",
            )
        )
    if variables:
        checks.append(
            _check(
                "QA variables",
                all(variables.values()),
                "All configured variables are set.",
                "Set the missing QA variables on the worker.",
            )
        )
    return PreflightReport(
        ready=all(check.status != "blocked" for check in checks),
        checks=tuple(checks),
        qa_variables=variables,
    )


async def _codex_check(codex: CodexTestRunner) -> PreflightCheck:
    try:
        await codex.require_ready()
    except LumonError as exc:
        return PreflightCheck(name="Codex CLI", status="blocked", detail=str(exc))
    return PreflightCheck(name="Codex CLI", status="ready", detail="Codex CLI is signed in.")


async def _capability_check(codex: CodexTestRunner, workspace: Path) -> PreflightCheck:
    name = "Capability checks"
    try:
        available = await codex.available_mcp_servers(workspace)
    except LumonError:
        available = ()
    if available:
        return PreflightCheck(
            name=name,
            status="ready",
            detail="Workspace MCP servers found. Auto Test checks read-only tools after UI tests.",
        )
    if CapabilityCatalog(workspace).discover().enabled:
        return PreflightCheck(
            name=name,
            status="ready",
            detail="Workspace Capabilities found. CLI access is checked during the test.",
        )
    return PreflightCheck(
        name=name, status="skipped", detail="No enabled Capabilities or eligible MCP servers."
    )


async def _jira_check(settings: AutoTestSettings) -> PreflightCheck:
    if not settings.jira_site or not settings.jira_project:
        return PreflightCheck(
            name="Jira", status="blocked", detail="Set the Jira site and project."
        )
    result = await verify_jira_connection(JiraSettings(settings.jira_site, settings.jira_project))
    return PreflightCheck(
        name="Jira", status="ready" if result.success else "blocked", detail=result.detail
    )


def _web_check(settings: AutoTestSettings, repositories: frozenset[str]) -> PreflightCheck:
    check = _check_web_target(settings, repositories)
    if check.status == "ready" and any(
        step.action == "fill" and not step.environment_variable
        for step in _web_setup_steps(settings)
    ):
        return PreflightCheck(
            name="Web", status="blocked", detail="Set a QA variable for each setup fill step."
        )
    return check


def _check_web_target(settings: AutoTestSettings, repositories: frozenset[str]) -> PreflightCheck:
    profiles = tuple(p for p in platform_profiles(settings) if p.platform == "web")
    if not profiles and (settings.platforms or settings.ios is not None):
        return PreflightCheck(name="Web", status="skipped", detail="No Web platform is configured.")
    selected = frozenset(p.repository for p in profiles)
    if not repositories or not selected <= repositories:
        return PreflightCheck(
            name="Web", status="blocked", detail="Select a registered Workspace repository."
        )
    try:
        for profile in profiles:
            for env in profile.environments:
                if env.startup_command:
                    check_startup_url(env)
    except PreflightError as exc:
        return PreflightCheck(name="Web", status="blocked", detail=str(exc))
    message = (
        "Web settings are ready." if selected else "Auto Test will find the Web build in source."
    )
    return PreflightCheck(name="Web", status="ready", detail=message)


async def _browser_check(
    platform: PreflightCheck, codex: CodexTestRunner, workspace: Path
) -> PreflightCheck:
    name = "Playwright Chromium"
    if platform.status != "ready":
        return PreflightCheck(name=name, status="skipped", detail=platform.detail)
    try:
        async with local_chromium() as browser:
            version = browser.version
            page = await browser.new_page()
            await page.goto("about:blank", wait_until="domcontentloaded", timeout=10000)
            await codex.require_computer_use(workspace, chromium_host(browser))
    except LumonError as exc:
        return PreflightCheck(name=name, status="blocked", detail=str(exc))
    except (PlaywrightError, OSError):
        return PreflightCheck(
            name=name,
            status="blocked",
            detail="Start local Chromium. Install it with `python -m playwright install chromium`.",
        )
    return PreflightCheck(
        name=name,
        status="ready",
        detail=f"Chromium {version} and Codex Computer Use are available.",
    )


async def _android_check(
    settings: AutoTestSettings, repositories: frozenset[str], environment: Mapping[str, str]
) -> PreflightCheck | None:
    selected = {p.repository for p in platform_profiles(settings) if p.platform == "android"}
    if not selected:
        return None
    if not selected <= repositories:
        return PreflightCheck(
            name="Android", status="blocked", detail="Select a registered Android repository."
        )
    try:
        sdk = android_sdk(environment)
        await command(
            (sdk.emulator, "-accel-check"), label="Check Android emulator acceleration", timeout=15
        )
        await command(
            (str(sdk.tools / "apksigner"), "version"),
            label="Check Android apksigner and Java",
            timeout=15,
        )
    except PreflightError as exc:
        return PreflightCheck(name="Android", status="blocked", detail=str(exc))
    return PreflightCheck(
        name="Android",
        status="ready",
        detail=f"Android Emulator and {sdk.image.name} system image available.",
    )


async def _ios_check(
    settings: AutoTestSettings,
    repositories: frozenset[str],
    codex: CodexTestRunner,
    workspace: Path,
) -> PreflightCheck | None:
    selected = {p.repository for p in platform_profiles(settings) if p.platform == "ios"}
    if not selected:
        if settings.ios is None:
            return None
        selected.add(settings.ios.repository)
    name = "iOS"
    if not selected <= repositories:
        return PreflightCheck(
            name=name, status="blocked", detail="Select a registered iOS repository."
        )
    if shutil.which("xcrun") is None:
        return PreflightCheck(name=name, status="blocked", detail="Install Xcode on the worker.")
    try:
        await available_iphone()
    except PreflightError:
        return PreflightCheck(
            name=name, status="blocked", detail="Install an iOS runtime with an available iPhone."
        )
    try:
        host, _ = await simulator_host()
        await codex.require_computer_use(workspace, host)
    except LumonError as exc:
        return PreflightCheck(name=name, status="blocked", detail=str(exc))
    return PreflightCheck(
        name=name,
        status="ready",
        detail=f"An iPhone simulator, {host.names[0]} and Codex Computer Use are available.",
    )


def _web_setup_steps(settings: AutoTestSettings) -> tuple[TargetSetup, ...]:
    return tuple(
        step
        for profile in platform_profiles(settings)
        if profile.platform == "web"
        for environment in profile.environments
        for step in environment.setup
    )


def _credential_names(settings: AutoTestSettings) -> list[str]:
    names: set[str] = set()
    for profile in platform_profiles(settings):
        for environment in profile.environments:
            if not environment.accounts:
                names.update(
                    step.environment_variable
                    for step in environment.setup
                    if step.action == "fill" and step.environment_variable
                )
                continue
            for account in environment.accounts:
                if not isinstance(account, SavedLoginProfile):
                    names.update((account.username_variable, account.password_variable))
    return sorted(names)


def _check(name: str, ready: bool, success: str, failure: str) -> PreflightCheck:
    return PreflightCheck(
        name=name, status="ready" if ready else "blocked", detail=success if ready else failure
    )
