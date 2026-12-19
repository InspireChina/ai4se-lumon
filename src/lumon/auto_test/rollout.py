"""Read only the selected QA rollout. Capability text never runs as a shell script."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from lumon.auto_test.config import TestEnvironment
from lumon.auto_test.probes import DeploymentError
from lumon.auto_test.process import CommandFailed, CommandTimeout, command
from lumon.errors import PreflightError

_ENV = {
    "development": {"dev", "development"},
    "test": {"test", "qa"},
    "staging": {"staging", "stage", "stg"},
    "uat": {"uat"},
}
_NAME = r"[a-z0-9][a-z0-9.-]*"
_SHA = re.compile(r"(?:[a-f0-9]{40}|[a-f0-9]{64})")
# Project only rollout counters, revision metadata and image names. Never request
# a dump of the Pod template (which can include private environment values).
_TEMPLATE = (
    "{{range .items}}{{.metadata.namespace}}|{{.metadata.name}}|{{.metadata.generation}}|"
    "{{.status.observedGeneration}}|{{.spec.replicas}}|{{.status.replicas}}|"
    "{{.status.updatedReplicas}}|{{.status.readyReplicas}}|{{.status.availableReplicas}}|"
    "{{with .spec.template.metadata.annotations}}"
    '{{index . "org.opencontainers.image.revision"}}{{end}}|'
    '{{with .spec.template.metadata.labels}}{{index . "app.kubernetes.io/version"}}{{end}}|'
    '{{range .spec.template.spec.containers}}{{.name}}={{.image}},{{end}}{{"\\n"}}{{end}}'
)


@dataclass(frozen=True)
class Cluster:
    context: str
    namespace: str | None
    config: str | None


@dataclass(frozen=True)
class Rollout:
    image: str
    revision: str | None


def _matches(name: str, environment: TestEnvironment) -> bool:
    tokens = set(re.split(r"[-.]", name))
    other = {"prod", "production", "live", "prd"}
    for kind, labels in _ENV.items():
        if kind != environment:
            other.update(labels)
    return bool(tokens & _ENV[environment]) and not tokens.intersection(other)


def _config_file(line: str, guidance: str) -> str | None:
    # Parse only literal filenames or a single documented local variable assignment.
    flag = re.search(r"""\s--kubeconfig[= ]["']?([^"'\s]+)["']?(?=\s|$)""", line)
    if not flag:
        return None
    path = flag[1]
    if re.fullmatch(r"\$[A-Z_][A-Z_0-9]*", path):
        assignments = re.findall(
            rf"""^\s*(?:export +)?{path[1:]}=["']?([^"'\s]+)["']?\s*$""", guidance, re.M
        )
        if len(assignments) != 1:
            return None
        path = assignments[0]
    match = re.fullmatch(r"(?:~|\$HOME)/\.kube/([A-Za-z0-9][\w.-]*)", path)
    return match[1] if match else None


def cluster_for(guidance: str, environment: TestEnvironment) -> Cluster | None:
    """Accept an unambiguous, named QA context from kubectl read examples."""
    choices: set[Cluster] = set()
    for line in guidance.splitlines():
        if not re.match(r"^\s*kubectl\s", line) or not re.search(r"\sget\s", line):
            continue
        context = re.search(rf"\s--context[= ]({_NAME})(?=\s|$)", line)
        if not context or not _matches(context[1], environment):
            continue
        namespace = re.search(rf"\s(?:--namespace|-n)[= ]({_NAME})(?=\s|$)", line)
        if namespace:
            if not _matches(namespace[1], environment):
                continue
        elif not re.search(r"\s(?:-A|--all-namespaces)(?=\s|$)", line):
            continue
        config = _config_file(line, guidance)
        if "--kubeconfig" in line and not config:
            continue
        choices.add(Cluster(context[1], namespace[1] if namespace else None, config))
    if len(choices) > 1:
        raise DeploymentError("Multiple QA Kubernetes contexts or namespaces match.")
    return next(iter(choices), None)


def _select_image(containers: str, repository: str) -> str:
    images: list[str] = []
    for item in containers.rstrip(",").split(","):
        _, _, image = item.partition("=")
        basename = image.split("@")[0].rsplit("/", 1)[-1].split(":")[0]
        if basename == repository:
            images.append(image)
    if len(images) != 1 or not images[0]:
        raise DeploymentError("No unique application container matches the repository.")
    return images[0]


def _parse(
    output: bytes, cluster: Cluster, repository: str, environment: TestEnvironment
) -> Rollout:
    rows = output.decode(errors="replace").strip().splitlines()
    fields = rows[0].split("|") if len(rows) == 1 else []
    if len(fields) != 12:
        raise DeploymentError("Expected one matching Kubernetes deployment.")
    namespace, name, generation, observed, desired, *replicas, annotation, version, containers = (
        fields
    )
    if (
        name != repository
        or not _matches(namespace, environment)
        or (cluster.namespace and namespace != cluster.namespace)
    ):
        raise DeploymentError("The deployment does not match the QA namespace and repository.")
    if (
        not re.fullmatch("[1-9][0-9]*", generation)
        or generation != observed
        or not re.fullmatch("[1-9][0-9]*", desired)
        or set(replicas) != {desired}
    ):
        raise DeploymentError(
            "Rollout incomplete. Check the generation and updated, ready and available replicas."
        )
    image = _select_image(containers, repository)
    tag = image.split("@")[0].rsplit("/", 1)[-1].partition(":")[2]
    # An image digest is not a Git revision.
    versions = {
        part
        for value in (tag, annotation, version)
        for part in re.split(r"[-_.]", value)
        if _SHA.fullmatch(part)
    }
    if len(versions) > 1:
        raise DeploymentError("The rollout reports conflicting Git revisions.")
    return Rollout(image, next(iter(versions), None))


async def read_rollout(cluster: Cluster, repository: str, environment: TestEnvironment) -> Rollout:
    if (
        not re.fullmatch(_NAME, repository)
        or not _matches(cluster.context, environment)
        or (cluster.namespace and not _matches(cluster.namespace, environment))
    ):
        raise DeploymentError("Check the Kubernetes deployment name and QA context.")
    args = ["kubectl", "get", "deployments", "--context", cluster.context]
    if cluster.config:
        config = Path.home().resolve() / ".kube" / cluster.config
        if config.resolve() != config or not config.is_file():
            raise DeploymentError("Check the local QA kubeconfig file.")
        args.extend(["--kubeconfig", str(config)])
    if cluster.namespace:
        args.extend(["--namespace", cluster.namespace])
    else:
        args.append("--all-namespaces")
    args.extend(
        [
            "--field-selector",
            f"metadata.name={repository}",
            "--request-timeout=12s",
            "-o",
            "go-template=" + _TEMPLATE,
        ]
    )
    try:
        output = await command(
            tuple(args), label="Read QA deployment", read=True, timeout=18, max_output=16384
        )
    except (TimeoutError, CommandTimeout) as exc:
        raise DeploymentError("The QA deployment query timed out.") from exc
    except CommandFailed as exc:
        raise DeploymentError("Check the QA cluster login and read permissions.") from exc
    except (OSError, PreflightError) as exc:
        raise DeploymentError("Check kubectl and the selected QA context.") from exc
    return _parse(output, cluster, repository, environment)
