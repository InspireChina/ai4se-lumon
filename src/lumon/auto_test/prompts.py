"""Assemble a single private Agent request. Never serialize the prompt to a receipt."""

import json
from base64 import b64encode
from collections.abc import Mapping
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlsplit

from lumon.agents.agent.prompt import render_automation_prompt
from lumon.auto_test.config import AutoTestSettings, PlatformEnvironment, SavedLoginProfile
from lumon.auto_test.diagnostics import Redact, TestRedactor, redact_diagnostic
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.model import TestRun
from lumon.auto_test.platforms import platform_profiles
from lumon.auto_test.sources import Sources
from lumon.auto_test.workflow import read_workflow, validate_workflow
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.capabilities.model import CapabilityDefinition
from lumon.flows.catalog import FlowCatalog


def render_available_capabilities(
    capabilities: tuple[CapabilityDefinition, ...],
    redact: Redact,
) -> str:
    if not capabilities:
        return "(当前无已启用的 Workspace Capability)"
    lines: list[str] = []
    for item in capabilities:
        capability_id = " ".join(redact(item.capability_id).split())
        name = " ".join(redact_diagnostic(item.name, redact)[:240].split())
        brief = " ".join(redact_diagnostic(item.brief, redact)[:1200].split())
        lines.append(
            f"- id: {capability_id}; name: {name}; brief: {brief}; "
            f"full detail: {redact(item.path.as_posix())}"
        )
    return "\n".join(lines)


def _json(item: object) -> str:
    return json.dumps(item, ensure_ascii=False, indent=2, default=str).replace("<", "\\u003c")


def _encode(secret: str | None) -> str | None:
    return b64encode(secret.encode()).decode() if secret else None


def _accounts(
    env: PlatformEnvironment, variables: Mapping[str, str], clean: Redact
) -> list[dict[str, str | None]]:
    accounts: list[dict[str, str | None]] = []
    for account in env.accounts:
        if isinstance(account, SavedLoginProfile):
            username = account.username
            password = account.password.get_secret_value() if account.password else None
        else:
            username = variables.get(account.username_variable)
            password = variables.get(account.password_variable)
        accounts.append(
            {
                "note": clean(account.note),
                "username_b64": _encode(username),
                "password_b64": _encode(password),
            }
        )
    return accounts


def _targets(
    settings: AutoTestSettings,
    variables: Mapping[str, str],
    products: dict[tuple[str, str], Path],
    redact: TestRedactor,
) -> list[dict[str, object]]:
    targets: list[dict[str, object]] = []
    clean = TestRedactor(qa_values=redact.qa_values)
    for profile in platform_profiles(settings):
        for env in profile.environments:
            legacy = None
            if settings.platforms is None:
                legacy = settings.web if profile.platform == "web" else settings.ios
            setup = legacy.setup if legacy else env.setup
            target: dict[str, object] = {
                "name": clean(profile.name),
                "platform": profile.platform,
                "repository": profile.repository,
                "environment": clean(env.name),
                "kind": env.kind,
                "description": clean(env.description),
                "app_url": clean(env.app_url),
                "startup_command": clean(env.startup_command),
                "build_command": clean(env.build_command),
                "app_path": clean(env.app_path),
                "bundle_id": clean(env.bundle_id),
                "accounts": _accounts(env, variables, clean),
                "setup": [
                    {
                        "action": step.action,
                        "selector": clean(step.selector),
                        "field": step.environment_variable,
                        "value_b64": _encode(variables.get(step.environment_variable))
                        if not env.accounts
                        else None,
                    }
                    for step in setup
                ],
            }
            if legacy:
                target["build"] = [[clean(arg) for arg in command] for command in legacy.build]
                target["settings"] = {
                    name: clean(str(item))
                    for name, item in legacy.model_dump(exclude={"build", "setup"}).items()
                    if item is not None
                }
            if env.fetch_url:
                # The worker downloads the build. Never delegate the URL credentials.
                url = urlsplit(env.fetch_url.get_secret_value())
                target["fetch_url"] = f"https://{url.netloc.rsplit('@', 1)[-1]}{url.path}"
                target["verified_product"] = products[(profile.name, env.name)]
            targets.append(target)
    return targets


def test_prompt(
    run: TestRun,
    issue: JiraIssue,
    settings: AutoTestSettings,
    sources: Sources,
    products: dict[tuple[str, str], Path],
    inbox: Path,
    variables: Mapping[str, str],
    redact: TestRedactor,
) -> str:
    workspace = sources.workspace
    capabilities = CapabilityCatalog(workspace).discover().enabled
    flows = [
        asdict(item.flow_brief)
        for item in FlowCatalog(workspace).discover().enabled
        if not item.planning_skill
    ]
    repositories = [
        {**item.revision.model_dump(), "path": item.path} for item in sources.pinned.values()
    ]
    jira = {**asdict(issue), "answers": [a.model_dump() for a in issue.answers]}
    return render_automation_prompt(
        "auto_test.md",
        run_id=str(run.run_id),
        inbox=str(inbox),
        jira=redact(_json(jira)),
        workflow=redact(validate_workflow(read_workflow(workspace).source)),
        repositories=_json(repositories),
        platforms=_json(_targets(settings, variables, products, redact)),
        origins=redact(_json(settings.qa_environments)),
        flows=redact(_json(flows)),
        capabilities=render_available_capabilities(capabilities, redact),
        questions="不可提问" if run.pilot else "最多 3 个问题",
    )
