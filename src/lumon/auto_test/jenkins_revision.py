"""Correlate a live numeric image tag with a single Jenkins Git checkout."""

from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, ValidationError

from lumon.auto_test.config import https_origin
from lumon.auto_test.probes import DeploymentError
from lumon.auto_test.sources import Sources


class _Revision(BaseModel):
    sha: str = Field(alias="SHA1", pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


class _Action(BaseModel):
    revision: _Revision | None = Field(default=None, alias="lastBuiltRevision")
    remotes: tuple[str, ...] = Field(default=(), alias="remoteUrls")


class _Build(BaseModel):
    number: int
    building: bool
    result: str
    actions: tuple[_Action, ...]


def _remote(url: str) -> str:
    return re.sub(r"^git@([^:]+):", r"https://\1/", url).removesuffix(".git")


async def _metadata(base: str, repository: str, number: str) -> _Build:
    try:
        https_origin(base)
        parsed = urlsplit(base)
        if parsed.query or parsed.fragment:
            raise ValueError
    except ValueError:
        raise DeploymentError("Set JENKINS_URL to the HTTPS Jenkins root.") from None
    url = f"{base.rstrip('/')}/job/{repository}/{number}/api/json"
    tree = "number,building,result,actions[remoteUrls,lastBuiltRevision[SHA1]]"
    user = os.getenv("JENKINS_USER_ID")
    token = os.getenv("JENKINS_API_TOKEN")
    auth = (user, token) if user and token else None
    try:
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=10) as client:
            async with client.stream("GET", url, params={"tree": tree}, auth=auth) as response:
                response.raise_for_status()
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > 65536:
                        raise DeploymentError("Jenkins returned too much build metadata.")
                return _Build.model_validate_json(body, strict=True)
    except (httpx.HTTPError, ValidationError) as exc:
        raise DeploymentError(
            "Check the Jenkins job name and access to Git build metadata."
        ) from exc


async def build_revision(sources: Sources, repository: str, image: str) -> str:
    name, _, number = image.partition("@")[0].rpartition(":")
    if not re.fullmatch(r"[1-9][0-9]{0,14}", number) or name.rsplit("/", 1)[-1] != repository:
        raise DeploymentError("The rollout has no full Git revision or traceable build number.")
    pipeline = await sources.context(repository, "read", "Jenkinsfile")
    # A Jenkins success alone is not evidence of the deployed artifact. Require
    # the pinned pipeline to publish this exact image under its build number.
    pattern = rf'docker\s+push\s+{re.escape(name)}:\$\{{BUILD_(?:ID|NUMBER)\}}(?=[\s"\'])'
    commands = (line.strip() for line in pipeline.splitlines())
    if not any(re.match(r"""(?:sh\s+["']?)?""" + pattern, line) for line in commands):
        raise DeploymentError("The pinned pipeline does not link this image to a Jenkins build.")
    build = await _metadata(os.getenv("JENKINS_URL", ""), repository, number)
    if build.number != int(number) or build.building or build.result != "SUCCESS":
        raise DeploymentError("The deployed build has no matching successful Jenkins record.")
    source = await sources.pin(repository)
    checkouts = [action for action in build.actions if action.revision]
    if (
        len(checkouts) != 1
        or not checkouts[0].revision
        or tuple(map(_remote, checkouts[0].remotes)) != (_remote(source.repository.url),)
    ):
        raise DeploymentError("Jenkins did not identify one Git checkout for the deployed image.")
    return checkouts[0].revision.sha
