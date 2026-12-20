"""Prepare scoped QA records and verify UI outcomes using enabled Capabilities."""

from __future__ import annotations

from collections.abc import AsyncGenerator, Collection
from contextlib import asynccontextmanager

from pydantic import Field, ValidationError

from lumon.auto_test.codex_runner import AutoTestTool, CodexTestRunner, CommandEvidence
from lumon.auto_test.config import Identifier, TestEnvironment
from lumon.auto_test.diagnostics import Redact, redact_diagnostic
from lumon.auto_test.fixtures import CleanupError
from lumon.auto_test.model import CapabilityCheckOutcome, Case, LookupData, Observation, Record
from lumon.auto_test.planning import read_enabled_capability
from lumon.auto_test.platforms import platform_account_pool, platform_profiles
from lumon.auto_test.prompts import render_context, render_prompt
from lumon.auto_test.runtime import TestRuntime
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import LumonError, PreflightError


class _CapabilityRequest(Record):
    capability_id: str = Field(max_length=64)


class _CapabilityResults(Record):
    checks: tuple[CapabilityCheckOutcome, ...] = Field(max_length=8)


class _LookupResult(Record):
    reference: Identifier | None
    reason: str | None = Field(default=None, max_length=240)


def _lookup_accounts(
    runtime: TestRuntime,
    case: Case,
    kind: TestEnvironment,
    selections: tuple[tuple[str, str], ...],
) -> dict[str, dict[str, str]]:
    roles = {
        "web": case.web_login_account,
        "ios": case.ios_login_account,
        "android": case.android_login_account,
    }
    accounts: dict[str, dict[str, str]] = {}
    for number, profile in enumerate(platform_profiles(runtime.settings), 1):
        platform = profile.platform
        reference = roles[platform]
        if platform not in case.platforms or not reference:
            continue
        if (platform, profile.name) not in case.targets() and (
            platform,
            None,
        ) not in case.targets():
            continue
        for index, env in enumerate(profile.environments, 1):
            if env.kind != kind or (selections and (profile.name, env.name) not in selections):
                continue
            account = platform_account_pool(number, index, env).get(reference)
            if account:
                accounts[platform] = {
                    "id": reference,
                    "target": runtime.redactor(profile.name),
                    "environment": runtime.redactor(env.name),
                    "username": runtime.lookup_username(account),
                    "note": redact_diagnostic(account.note, runtime.redactor),
                }
    if any(roles[p] and p not in accounts for p in case.platforms):
        raise PreflightError("No matching QA account for this lookup.")
    return accounts


async def lookup_reference(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    option: LookupData,
    environment: TestEnvironment,
    requirement: str,
    case: Case,
    *,
    selections: tuple[tuple[str, str], ...] = (),
) -> str:
    workspace = runtime.sources.workspace
    if option.server is None and not option.capability_id:
        raise PreflightError("A CLI lookup requires an enabled QA Capability.")
    if option.server and option.server not in await codex.available_mcp_servers(workspace):
        raise PreflightError("The requested read-only QA tool is unavailable.")
    guidance = ""
    if option.capability_id:
        catalog = CapabilityCatalog(workspace)
        capability = catalog.read(option.capability_id)
        if not capability.enabled:
            raise PreflightError("The QA Capability is disabled.")
        guidance = redact_diagnostic(capability.content, runtime.redactor)[:12000]
    prompt = render_context(
        "data.lookup_context",
        environment=environment,
        requirement=requirement,
        capability=guidance,
        accounts=_lookup_accounts(runtime, case, environment, selections),
        case=runtime.redactor(case.title),
        preconditions=redact_diagnostic(case.preconditions, runtime.redactor),
    )
    rules = render_prompt(
        "data.lookup", route=render_prompt("data.mcp" if option.server else "data.cli")
    )
    servers = (option.server,) if option.server else ()
    async with codex.session(allowed_mcp_servers=servers, workspace=workspace) as session:
        reply = await session.turn(
            prompt, None, _LookupResult.model_json_schema(), instructions=rules, timeout=90
        )
        try:
            lookup = _LookupResult.model_validate_json(reply)
        except ValidationError:
            raise PreflightError("Invalid QA lookup result.") from None
        reference = lookup.reference
        if not reference and lookup.reason:
            raise PreflightError(redact_diagnostic(lookup.reason, runtime.redactor)[:240])
        if not reference:
            raise PreflightError("No matching reference confirmed by the QA tool.")
        if option.server is None:
            if not session.commands.contains(reference):
                raise PreflightError("No matching reference in successful CLI output.")
        elif option.server not in session.successful_mcp_servers or not session.observed_reference(
            reference
        ):
            raise PreflightError("No matching reference confirmed by the QA tool.")
        return reference


class _ProvisionResult(Record):
    reference: Identifier | None
    write_attempted: bool


class _Cleanup(Record):
    clean: bool


@asynccontextmanager
async def provision_record(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    case: Case,
    *,
    environment: TestEnvironment,
    selections: tuple[tuple[str, str], ...],
    capability_id: str,
    tag: str,
    requirement: str,
) -> AsyncGenerator[str]:
    workspace = runtime.sources.workspace
    catalog = CapabilityCatalog(workspace)
    guidance = read_enabled_capability(
        catalog, catalog.discover().enabled, capability_id, runtime.redactor
    )
    agent = codex.story
    if not guidance or not agent:
        raise PreflightError("No enabled QA setup Capability for this Story.")
    accounts = _lookup_accounts(runtime, case, environment, selections)
    context = render_context(
        "data.record_context",
        environment=environment,
        targets=selections,
        tag=tag,
        capability=guidance,
        accounts=accounts,
    )
    cleanup = True
    try:
        async with codex.session(workspace=workspace) as session:
            reply = await session.turn(
                render_prompt("data.request", context=context, requirement=requirement),
                None,
                _ProvisionResult.model_json_schema(),
                instructions=render_prompt("data.provision"),
                timeout=120,
            )
            receipt = _ProvisionResult.model_validate_json(reply)
            if not receipt.reference:
                cleanup = receipt.write_attempted
                raise PreflightError("No reversible QA setup was available.")
            if not receipt.write_attempted or not session.commands.contains(
                f"{tag}\t{receipt.reference}"
            ):
                raise PreflightError("QA setup did not confirm the new record.")
        yield receipt.reference
    finally:
        # A failed turn can still have committed a write. Reconcile by tag, never by guessed ID.
        if cleanup:
            try:
                with agent.cleanup_scope():
                    async with codex.session(workspace=workspace) as session:
                        reply = await session.turn(
                            context,
                            None,
                            _Cleanup.model_json_schema(),
                            instructions=render_prompt("data.cleanup"),
                            timeout=90,
                        )
                    verified = _Cleanup.model_validate_json(reply)
                    if not verified.clean or not session.commands.contains(f"{tag}\t0"):
                        raise PreflightError("QA cleanup not verified.")
            except (LumonError, ValueError, OSError, TimeoutError) as exc:
                raise CleanupError(f"Verify QA cleanup for {tag}.") from exc


async def compare_capabilities(
    runtime: TestRuntime, codex: CodexTestRunner, case: Case, case_id: str, attempt: int
) -> tuple[Observation, ...]:
    try:
        outcome, servers, commands = await _run_comparison(runtime, codex, case)
        observations = _observations(
            case, outcome, servers, commands, redact=runtime.redactor, attempt=attempt
        )
    except (LumonError, OSError, TimeoutError) as exc:
        detail = redact_diagnostic(str(exc), runtime.redactor)[:500]
        observations = tuple(
            _as_observation(redact_diagnostic(check, runtime.redactor), detail, attempt)
            for check in case.capability_checks
        )
    if runtime.log is not None:
        for observation in observations:
            target = observation.target or "unverified"
            status = "matched" if observation.matched else "review"
            runtime.log.append(
                f"{case_id} capability [{target}] · {status} · {observation.actual}\n"
            )
    return observations


async def _run_comparison(
    runtime: TestRuntime, codex: CodexTestRunner, case: Case
) -> tuple[_CapabilityResults, frozenset[str], CommandEvidence | None]:
    environments = runtime.selected_environments(case.targets())
    workspace = runtime.sources.workspace
    catalog = CapabilityCatalog(workspace)
    capabilities = catalog.discover().enabled
    try:
        available = await codex.available_mcp_servers(workspace)
    except LumonError:
        if not capabilities:
            raise
        available = ()
    if not available and not capabilities:
        raise PreflightError("No eligible Workspace MCP server or CLI Capability is configured.")
    redact = runtime.redactor
    read_cli_guidance = False

    async def read_capability(arguments: object) -> dict[str, str]:
        nonlocal read_cli_guidance
        request = _CapabilityRequest.model_validate(arguments)
        content = read_enabled_capability(catalog, capabilities, request.capability_id, redact)
        if not content:
            return {"type": "inputText", "text": render_prompt("tools.no_capability")}
        read_cli_guidance = True
        return {"type": "inputText", "text": content}

    tool = AutoTestTool(
        name="capability_context",
        description=render_prompt("tools.capability_context"),
        input_schema=_CapabilityRequest.model_json_schema(),
        handle=read_capability,
        max_calls=8,
    )
    prompt = render_context(
        "data.verification_context",
        qa_environments=[
            {
                "platform": environment.platform,
                "target": redact(environment.target) if environment.target is not None else None,
                "name": redact(environment.name) if environment.name is not None else None,
                "kind": environment.kind,
            }
            for environment in environments
        ],
        test_data=redact_diagnostic(case.test_data, redact),
        enabled_capabilities=[redact(item.capability_id) for item in capabilities],
        checks=[
            {"number": number, "expected": redact_diagnostic(check, redact)}
            for number, check in enumerate(case.capability_checks, 1)
        ],
    )
    async with codex.session(allowed_mcp_servers=available, workspace=workspace) as session:
        reply = await session.turn(
            prompt,
            tool,
            _CapabilityResults.model_json_schema(),
            instructions=render_prompt("data.verify"),
            timeout=180,
        )
        servers = frozenset(session.successful_mcp_servers)
        commands = session.commands if read_cli_guidance else None
    try:
        return _CapabilityResults.model_validate_json(reply), servers, commands
    except ValidationError:
        raise PreflightError("Codex returned an invalid Capability result.") from None


def _observations(
    case: Case,
    results: _CapabilityResults,
    servers: Collection[str],
    commands: CommandEvidence | None,
    *,
    redact: Redact,
    attempt: int,
) -> tuple[Observation, ...]:
    reported = {check.number: check for check in results.checks}
    if len(results.checks) != len(reported) or reported.keys() != set(
        range(1, len(case.capability_checks) + 1)
    ):
        raise PreflightError("Codex did not return one result per Capability check.")
    observations: list[Observation] = []
    for number, expectation in enumerate(case.capability_checks, 1):
        expected = redact_diagnostic(expectation, redact)
        result = reported[number]
        if result.server is None:
            if not commands or not commands.contains(result.actual):
                observations.append(
                    _as_observation(expected, "No CLI output confirmed this check.", attempt)
                )
                continue
        elif result.server not in servers:
            observations.append(
                _as_observation(expected, "No read-only MCP tool confirmed this check.", attempt)
            )
            continue
        observations.append(
            _as_observation(
                expected,
                redact_diagnostic(result.actual, redact),
                attempt,
                target=redact(result.server) if result.server else "CLI",
                matched=result.status == "matched",
            )
        )
    return tuple(observations)


def _as_observation(
    expected: str, actual: str, attempt: int, *, target: str | None = None, matched: bool = False
) -> Observation:
    return Observation(
        platform="capability",
        target=target,
        expected=expected,
        actual=actual,
        matched=matched,
        visible=False,
        video_seconds=None,
        attempt=attempt,
        recording=None,
        status="passed" if matched else "review",
    )
