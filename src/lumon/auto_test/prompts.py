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
from lumon.auto_test.platforms import platform_targets
from lumon.auto_test.sources import Sources
from lumon.auto_test.workflow import read_workflow, validate_workflow
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.capabilities.model import CapabilityDefinition
from lumon.flows.catalog import FlowCatalog
from lumon.flows.model import FlowDefinition
from lumon.workspace.model import RepositoryRecord


def _remote_slug(url: str) -> str | None:
    parsed = urlsplit(url)
    if parsed.scheme in {"http", "https", "ssh"}:
        slug = parsed.path.strip("/").removesuffix(".git")
        return slug or None
    if not parsed.scheme and ":" in parsed.path:
        _, raw_path = parsed.path.split(":", 1)
        slug = raw_path.strip("/").removesuffix(".git")
        return slug or None
    return None


def render_registered_repositories(
    repositories: tuple[RepositoryRecord, ...],
    redact: Redact,
) -> str:
    if not repositories:
        return "(当前无已登记仓库)"
    lines: list[str] = []
    for record in repositories:
        parts = [f"repository: {redact(record.name)}", f"branch: {redact(record.branch)}"]
        if record.mcp_server:
            parts.append(f"mcp: {redact(record.mcp_server)}")
        remote = _remote_slug(record.url)
        if remote:
            parts.append(f"remote: {redact(remote)}")
        lines.append("- " + "; ".join(parts))
    return "\n".join(lines)


def render_available_flows(
    flows: tuple[FlowDefinition, ...],
    redact: Redact,
) -> str:
    if not flows:
        return "(当前无已启用的 Workspace Flow)"
    lines: list[str] = []
    for item in flows:
        flow_id = " ".join(redact(item.flow_id).split())
        brief = " ".join(redact_diagnostic(item.brief, redact)[:1200].split())
        lines.append(
            f"- id: {flow_id}; brief: {brief}; full detail: {redact(item.path.as_posix())}"
        )
    return "\n".join(lines)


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
    redact: TestRedactor,
    fetch_url_files: Mapping[int, Path],
) -> list[dict[str, object]]:
    targets: list[dict[str, object]] = []
    clean = TestRedactor(qa_values=redact.qa_values)
    for number, (profile, env) in platform_targets(settings).items():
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
            target["fetch_url_file"] = str(fetch_url_files[number])
        targets.append(target)
    return targets


def test_prompt(
    run: TestRun,
    issue: JiraIssue,
    settings: AutoTestSettings,
    sources: Sources,
    inbox: Path,
    variables: Mapping[str, str],
    redact: TestRedactor,
    fetch_url_files: Mapping[int, Path],
) -> str:
    workspace = sources.workspace
    capabilities = CapabilityCatalog(workspace).discover().enabled
    flows = FlowCatalog(workspace).discover().enabled
    repositories = render_registered_repositories(sources.registered(), redact)
    jira = {
        **asdict(issue),
        "answers": [a.model_dump() for a in issue.answers],
        "clarifications": [
            thread.model_dump(include={"questions", "replies"}) for thread in issue.clarifications
        ],
    }
    return render_automation_prompt(
        "auto_test.md",
        run_id=str(run.run_id),
        inbox=str(inbox),
        jira=redact(_json(jira)),
        workflow=redact(validate_workflow(read_workflow(workspace).source)),
        repositories=repositories,
        platforms=_json(_targets(settings, variables, redact, fetch_url_files)),
        origins=redact(_json(settings.qa_environments)),
        flows=render_available_flows(flows, redact),
        capabilities=render_available_capabilities(capabilities, redact),
        questions="不可提问" if run.pilot else "最多 3 个问题",
    )
