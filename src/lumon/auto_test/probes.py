"""Choose version probes only for the deployments a case needs to verify."""

from lumon.auto_test.config import AutoTestSettings, QABackend, TestEnvironment, https_origin
from lumon.errors import PreflightError


class DeploymentError(PreflightError):
    """A safe, actionable diagnostic without raw provider output."""


def _scope(settings: AutoTestSettings, backend: QABackend) -> TestEnvironment | None:
    origin = https_origin(backend.version_url)
    for kind, origins in settings.qa_environments.items():
        if origin not in origins:
            continue
        if backend.environment and kind != backend.environment:
            raise PreflightError(
                f"Conflicting version probe environments for {backend.repository}."
            )
        return kind
    return backend.environment


def missing_deployments(
    settings: AutoTestSettings, repositories: tuple[str, ...], environments: set[TestEnvironment]
) -> list[tuple[str, TestEnvironment]]:
    missing: list[tuple[str, TestEnvironment]] = []
    for repository in dict.fromkeys(repositories):
        scopes = [
            _scope(settings, item) for item in settings.backends if item.repository == repository
        ]
        if None in scopes:
            # Never work around an ambiguous or legacy endpoint.
            continue
        missing.extend((repository, kind) for kind in sorted(environments) if kind not in scopes)
    return missing


def backend_probes(
    settings: AutoTestSettings,
    repositories: tuple[str, ...],
    environments: set[TestEnvironment],
    *,
    required: bool = True,
    verified: frozenset[tuple[str, TestEnvironment]] = frozenset(),
) -> list[tuple[str, str]]:
    probes: list[tuple[str, str]] = []
    for repository in dict.fromkeys(repositories):
        candidates = [
            (_scope(settings, item), item.version_url)
            for item in settings.backends
            if item.repository == repository
        ]
        # Only a single legacy endpoint for a single environment is unambiguous.
        if len(candidates) == 1 and candidates[0][0] is None and len(environments) <= 1:
            probes.append((repository, candidates[0][1]))
            continue
        selected = [(kind, url) for kind, url in candidates if kind in environments]
        missing = environments.difference(kind for kind, _ in selected)
        missing = {kind for kind in missing if (repository, kind) not in verified}
        if required and (not environments or missing):
            scope = ", ".join(sorted(missing)) or "the selected environment"
            raise PreflightError(
                f"Set a version probe for {repository} in {scope} in the workspace configuration."
            )
        probes.extend((repository, url) for _, url in selected)
    return probes
