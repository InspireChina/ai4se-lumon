"""Report Auto Test prerequisites without claiming issues or starting a test."""

from __future__ import annotations

import asyncio
import shutil
from collections.abc import Mapping

from lumon.agents.agent.runner import AgentRunner
from lumon.auto_test.config import AutoTestSettings, SavedLoginProfile
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.model import PreflightCheck, PreflightReport
from lumon.auto_test.platforms import platform_profiles
from lumon.tools.twg_jira import verify_jira_connection
from lumon.workspace.settings import JiraSettings


async def inspect_preflight(
    settings: AutoTestSettings,
    *,
    codex: AgentRunner,
    repositories: frozenset[str],
    environment: Mapping[str, str],
) -> PreflightReport:
    codex_check, jira = await asyncio.gather(_codex_check(codex), _jira_check(settings))
    redact = TestRedactor.from_settings(settings, environment)
    jira = jira.model_copy(update={"detail": redact_diagnostic(jira.detail, redact)})
    variables = {name: bool(environment.get(name)) for name in _credential_names(settings)}
    required = {profile.repository for profile in platform_profiles(settings)}
    checks = [
        codex_check,
        jira,
        _check(
            "Repositories",
            bool(repositories) and required <= repositories,
            "Test repositories registered.",
            "Select registered Workspace repositories.",
        ),
    ]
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


async def _codex_check(codex: AgentRunner) -> PreflightCheck:
    ready = codex.is_available() and await asyncio.to_thread(codex.is_authenticated)
    return _check(
        "Codex CLI", ready, "Codex CLI is signed in.", "Install and sign in to Codex CLI."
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


def _credential_names(settings: AutoTestSettings) -> list[str]:
    names: set[str] = set()
    if settings.platforms is None:
        for target in (settings.web, settings.ios):
            if target:
                names.update(
                    step.environment_variable for step in target.setup if step.environment_variable
                )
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
