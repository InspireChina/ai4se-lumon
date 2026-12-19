"""Read deployed revisions only when an explicit QA version probe is absent."""

from __future__ import annotations

import json
import re

from pydantic import Field, ValidationError

from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import TestEnvironment
from lumon.auto_test.model import Record
from lumon.auto_test.planning import read_enabled_capability
from lumon.auto_test.probes import backend_probes, missing_deployments
from lumon.auto_test.runtime import TestRuntime
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import LumonError, PreflightError

_DEPLOYMENT_TOOL = re.compile(r"(?:^|[-_. ])(?:kubectl|k8s|kubernetes|jenkins)(?:$|[-_. ])", re.I)

_RULES = """Verify only the named QA deployment using one supplied read-only Capability.
Use only an explicitly mapped non-production context, namespace and service.
For Kubernetes read the current rollout and all serving replicas. For Jenkins require
a current verified deployment record, not a build or a job result. No changes, logs,
secrets, production access, local git, branch guesses or short tags. Stop on ambiguity,
mixed versions, unready replicas or missing mappings. Return null when unverified.
Use kubectl get deployment/pods or a Jenkins CLI read. Extract one non-secret
tab-separated line from live metadata:
repository, environment, full Git SHA, ready. Never echo inputs or construct evidence
from the requested values. Return the capability_id and observed revision."""


class _Deployment(Record):
    capability_id: str
    revision: str = Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")


class _Response(Record):
    deployment: _Deployment | None


async def require_deployments(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    repositories: tuple[str, ...],
    environments: set[TestEnvironment],
) -> None:
    """Check availability before building. Preserve configured probes for execution."""
    for key in missing_deployments(runtime.settings, repositories, environments):
        if key not in runtime.deployment_checks:
            runtime.deployment_checks[key] = await _discover_deployment(runtime, codex, *key)
        if error := runtime.deployment_checks[key]:
            raise PreflightError(error)
    backend_probes(
        runtime.settings, repositories, environments, verified=runtime.verified_deployments
    )


async def _discover_deployment(
    runtime: TestRuntime, codex: CodexTestRunner, repository: str, environment: TestEnvironment
) -> str | None:
    """Return a safe blocker or record a verified match for this run and scope."""
    missing = (
        f"Set a version probe for {repository} in {environment} in the workspace configuration."
    )
    workspace = runtime.sources.workspace
    catalog = CapabilityCatalog(workspace)
    try:
        enabled = catalog.discover().enabled
        guidance: dict[str, str] = {}
        for item in enabled:
            if re.search(r"(?:^|[-_.])(?:prod|production)(?:$|[-_.])", item.capability_id):
                continue
            if not _DEPLOYMENT_TOOL.search(item.capability_id):
                continue
            content = read_enabled_capability(
                catalog, enabled, item.capability_id, runtime.redactor
            )
            if content:
                guidance[item.capability_id] = content
        if not guidance:
            return missing
        scope = {"repository": repository, "environment": environment, "capabilities": guidance}
        async with codex.session(workspace=workspace) as session:
            reply = await session.turn(
                json.dumps(scope, ensure_ascii=False),
                None,
                _Response.model_json_schema(),
                instructions=_RULES,
                timeout=60,
            )
            proof = _Response.model_validate_json(reply).deployment
            if not proof or proof.capability_id not in guidance:
                return missing
            line = f"{repository}\t{environment}\t{proof.revision}\tready"
            provider = "jenkins" if "jenkins" in proof.capability_id else "kubectl"
            if not session.commands.deployment_matches(provider, line):
                return missing
        source = await runtime.sources.pin(repository)
        if proof.revision != source.revision.sha:
            return (
                f"The QA deployment for {repository} in {environment} "
                "does not match the pinned revision."
            )
        if runtime.log:
            runtime.log.append(
                f"Verified {repository} in {environment} via {proof.capability_id} "
                f"at {proof.revision}.\n"
            )
        return None
    except (LumonError, OSError, TimeoutError, ValidationError):
        return missing
