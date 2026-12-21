"""Shared, read-only setup checks for CLI and Dashboard onboarding."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from lumon.agents.agent.config import AgentConfigStore
from lumon.agents.agent.runner import agent_codex_environment
from lumon.tools.browsers import find_chrome_binary
from lumon.tools.codex import resolve_codex_binary
from lumon.tools.github_auth import CommandRunner, DependencyState, github_authentication
from lumon.tools.github_repositories import resolve_github_binary
from lumon.tools.twg_jira import resolve_twg_binary, twg_identity_state


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    name: str
    state: DependencyState
    action: str | None = None
    documentation_url: str | None = None
    required: bool = True

    @property
    def label(self) -> str:
        return {
            "twg": "twg (Jira automation)",
            "chrome": "Chrome / Chromium (Auto Scan PDF)",
            "playwright_chromium": "Playwright Chromium (Auto Delivery email preview)",
        }.get(self.name, self.name)


@dataclass(frozen=True, slots=True)
class SetupReport:
    checks: tuple[DependencyCheck, ...]
    hosts: tuple[str, ...]

    @property
    def all_ready(self) -> bool:
        return all(check.state == "ready" for check in self.checks)

    @property
    def ready(self) -> bool:
        return all(check.state == "ready" for check in self.checks if check.required)


def inspect_lark_cli(runner: CommandRunner | None = None) -> DependencyCheck:
    """Check local Lark CLI user sign-in without verifying a mailbox or changing credentials."""
    documentation = "https://github.com/larksuite/cli#installation--quick-start"
    state = _lark_cli_state(runner or subprocess.run)
    action = {
        "missing": documentation,
        "needs_login": "lark-cli auth login --domain mail --domain docs --domain contact",
        "error": "lark-cli auth status --json",
    }.get(state)
    return DependencyCheck(
        "lark_cli",
        state,
        action,
        documentation,
        required=False,
    )


def _lark_cli_state(run: CommandRunner) -> DependencyState:
    executable = shutil.which("lark-cli")
    if executable is None:
        return "missing"
    try:
        result = run(
            [executable, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={
                **os.environ,
                "LARKSUITE_CLI_NO_UPDATE_NOTIFIER": "1",
                "LARKSUITE_CLI_NO_SKILLS_NOTIFIER": "1",
            },
        )
        payload: object = json.loads(result.stdout) if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return "error"
    identities = (
        cast(dict[str, object], payload).get("identities") if isinstance(payload, dict) else None
    )
    if not isinstance(identities, dict):
        return "error"
    user = cast(dict[str, object], identities).get("user")
    available = cast(dict[str, object], user).get("available") if isinstance(user, dict) else None
    if isinstance(available, bool):
        return "ready" if available else "needs_login"
    return "error"


def _twg_check(run: CommandRunner) -> DependencyCheck:
    binary = resolve_twg_binary()
    state: DependencyState
    if binary == "twg" and not shutil.which(binary):
        state = "missing"
    else:
        try:
            result = run(
                [
                    binary,
                    "whoami",
                    "--output",
                    "json",
                    "--output-summary",
                    "none",
                    "--timeout-ms",
                    "5000",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=8,
            )
            state = twg_identity_state(result.returncode, result.stdout)
        except FileNotFoundError:
            state = "missing"
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            state = "error"
    action = {
        "missing": "curl -fsSL --retry 2 https://teamwork-graph.atlassian.com/cli/install | bash",
        "needs_login": "twg login --force",
        "error": "twg doctor",
    }.get(state)
    return DependencyCheck("twg", state, action, required=False)


def _browser_checks(run: CommandRunner) -> tuple[DependencyCheck, DependencyCheck]:
    chrome = find_chrome_binary()
    pdf = DependencyCheck(
        "chrome",
        "ready" if chrome else "missing",
        None if chrome else "https://www.google.com/chrome/",
        required=False,
    )
    state: DependencyState = "error"
    try:
        result = run(
            [sys.executable, "-I", "-m", "lumon.tools.browsers"],
            capture_output=True,
            text=True,
            check=False,
            timeout=6,
        )
        if result.returncode == 0:
            state = "ready"
        elif result.returncode == 2:
            state = "missing"
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        state = "error"
    action = f"{shlex.quote(sys.executable)} -m playwright install chromium"
    return pdf, DependencyCheck(
        "playwright_chromium", state, None if state == "ready" else action, required=False
    )


class SetupInspector:
    """Inspect executable and login boundaries without starting an Agent."""

    def __init__(
        self, runner: CommandRunner | None = None, *, codex_home: Path | None = None
    ) -> None:
        self.codex_home = codex_home or AgentConfigStore().codex_home
        self._run = runner or subprocess.run

    def inspect(self) -> SetupReport:
        github = github_authentication(resolve_github_binary(), runner=self._run)
        github_action = {
            "missing": "brew install gh" if sys.platform == "darwin" else "https://cli.github.com/",
            "incompatible": "brew upgrade gh"
            if sys.platform == "darwin"
            else "https://cli.github.com/",
            "needs_login": "gh auth login --web",
            "error": "gh auth status",
        }.get(github.state)
        git_available = bool(shutil.which("git"))
        git_install = (
            "brew install git" if sys.platform == "darwin" else "https://git-scm.com/downloads"
        )
        git = DependencyCheck(
            "git",
            "ready" if git_available else "missing",
            None if git_available else git_install,
            "https://git-scm.com/downloads",
        )
        return SetupReport(
            (
                git,
                DependencyCheck(
                    "gh", github.state, github_action, "https://cli.github.com/", required=False
                ),
                self._codex_check(),
                _twg_check(self._run),
                *_browser_checks(self._run),
                inspect_lark_cli(self._run),
            ),
            github.hosts,
        )

    def _codex_check(self) -> DependencyCheck:
        documentation = "https://developers.openai.com/codex/cli/"
        binary = resolve_codex_binary()
        if not shutil.which(binary):
            return DependencyCheck(
                "codex",
                "missing",
                "curl -fsSL https://chatgpt.com/codex/install.sh | sh",
                documentation,
            )
        try:
            result = self._run(
                [binary, "login", "status"],
                env=agent_codex_environment(self.codex_home),
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired):
            return DependencyCheck("codex", "error", "lumon agent doctor", documentation)
        if result.returncode == 0:
            return DependencyCheck("codex", "ready", documentation_url=documentation)
        # A non-zero status can be a CLI failure, not only a missing login.
        if "not logged in" in (result.stdout + result.stderr).lower():
            return DependencyCheck("codex", "needs_login", "lumon agent codex-login", documentation)
        return DependencyCheck("codex", "error", "lumon agent doctor", documentation)
