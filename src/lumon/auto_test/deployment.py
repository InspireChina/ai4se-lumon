"""Read deployed revisions only when an explicit QA version probe is absent."""

from __future__ import annotations

import json
import re

from pydantic import Field, ValidationError

from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import TestEnvironment
from lumon.auto_test.jenkins_revision import build_revision
from lumon.auto_test.model import Record
from lumon.auto_test.planning import read_enabled_capability
from lumon.auto_test.probes import DeploymentError, backend_probes, missing_deployments
from lumon.auto_test.rollout import cluster_for, read_rollout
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
    try:
        guidance = _guidance(runtime)
        if not guidance:
            return f"No enabled QA deployment reader. {missing}"
        proof = await _live_proof(runtime, guidance, repository, environment)
        if proof is None:
            proof = await _agent_proof(runtime, codex, guidance, repository, environment)
    except DeploymentError as exc:
        return f"{exc} {missing}"
    except TimeoutError:
        return f"The deployment check timed out. {missing}"
    except (LumonError, OSError, ValidationError):
        return f"Could not verify the deployment reader response. {missing}"
    try:
        source = await runtime.sources.pin(repository)
    except (LumonError, OSError):
        return f"Could not pin {repository} for the deployment comparison."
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


def _guidance(runtime: TestRuntime) -> dict[str, str]:
    catalog = CapabilityCatalog(runtime.sources.workspace)
    enabled = catalog.discover().enabled
    guidance: dict[str, str] = {}
    for item in enabled:
        if re.search(r"(?:^|[-_.])(?:prod|production)(?:$|[-_.])", item.capability_id, re.I):
            continue
        if not _DEPLOYMENT_TOOL.search(item.capability_id):
            continue
        content = read_enabled_capability(catalog, enabled, item.capability_id, runtime.redactor)
        if content:
            guidance[item.capability_id] = content
    return guidance


async def _live_proof(
    runtime: TestRuntime, guidance: dict[str, str], repository: str, environment: TestEnvironment
) -> _Deployment | None:
    readers = {
        cluster: key
        for key, content in guidance.items()
        if "jenkins" not in key and (cluster := cluster_for(content, environment))
    }
    if not readers:
        return None
    if len(readers) > 1:
        raise DeploymentError("Multiple QA deployment readers match the environment.")
    cluster, capability = readers.popitem()
    rollout = await read_rollout(cluster, repository, environment)
    revision = rollout.revision
    if not revision:
        if not any("jenkins" in key for key in guidance):
            raise DeploymentError("No full Git revision on the rollout. Check Jenkins access.")
        revision = await build_revision(runtime.sources, repository, rollout.image)
        capability += " + Jenkins"
    return _Deployment(capability_id=capability, revision=revision)


async def _agent_proof(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    guidance: dict[str, str],
    repository: str,
    environment: TestEnvironment,
) -> _Deployment:
    scope = {"repository": repository, "environment": environment, "capabilities": guidance}
    async with codex.session(workspace=runtime.sources.workspace) as session:
        reply = await session.turn(
            json.dumps(scope, ensure_ascii=False),
            None,
            _Response.model_json_schema(),
            instructions=_RULES,
            timeout=60,
        )
        proof = _Response.model_validate_json(reply).deployment
        if not proof or proof.capability_id not in guidance:
            raise DeploymentError(
                "No verified QA deployment. Check the service and environment mapping."
            )
        line = f"{repository}\t{environment}\t{proof.revision}\tready"
        provider = "jenkins" if "jenkins" in proof.capability_id else "kubectl"
        if not session.commands.deployment_matches(provider, line):
            raise DeploymentError("Missing or conflicting CLI evidence for the rollout.")
        return proof
