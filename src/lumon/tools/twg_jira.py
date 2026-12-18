"""Bounded TWG requests and a check for one Jira project."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from lumon.tools.github_auth import DependencyState
from lumon.workspace.settings import JiraSettings

_AUTH_ERRORS = {
    "AUTH_INVALID",
    "AUTH_REQUIRED",
    "AUTH_MISSING",
    "AUTH_EXPIRED",
    "AUTH_PROFILE_MISSING",
    "AUTH_NOT_CONFIGURED",
}


@dataclass(frozen=True, slots=True)
class JiraConnectionResult:
    success: bool
    detail: str


class _Project(BaseModel):
    key: str


class _Error(BaseModel):
    code: str = ""
    status: int | None = None
    httpStatus: int | None = None
    message: str = ""


type QueryError = Literal["login", "permission", "syntax", "timeout", "unavailable"]


class _Failure(BaseModel):
    error: _Error | None = None
    errors: list[_Error] = Field(default_factory=list[_Error])


def query_failure(payload: bytes) -> QueryError | None:
    """Classify TWG errors without forwarding provider text, queries or identity data."""
    try:
        reply = _Failure.model_validate_json(payload)
    except ValidationError:
        return "unavailable"
    error = reply.error or next(iter(reply.errors), None)
    if error is None:
        return None
    status = error.httpStatus or error.status
    code = error.code.upper()
    message = error.message.lower()
    if code in _AUTH_ERRORS or status == 401:
        return "login"
    if status == 403 or "FORBIDDEN" in code or "PERMISSION" in code or "permission" in message:
        return "permission"
    if status in (408, 504) or "TIMEOUT" in code:
        return "timeout"
    if (
        status == 400
        or "JQL" in code
        or code in {"BAD_REQUEST", "INVALID_QUERY"}
        or "jql" in message
    ):
        return "syntax"
    return "unavailable"


class _Identity(BaseModel):
    accountId: str
    accountStatus: str = "active"


class _IdentityReply(BaseModel):
    data: _Identity | None = None
    error: _Error | None = None
    errors: list[_Error] = Field(default_factory=list[_Error])
    ok: bool = True


def twg_identity_state(code: int, output: str) -> DependencyState:
    """Return only the login state. Never expose the TWG identity or diagnostics."""
    try:
        reply = _IdentityReply.model_validate_json(output)
    except ValidationError:
        return "error"
    error = reply.error or next(iter(reply.errors), None)
    if error and (error.code in _AUTH_ERRORS or (error.httpStatus or error.status) == 401):
        return "needs_login"
    if code or not reply.ok or reply.error or reply.errors or not reply.data:
        return "error"
    if not reply.data.accountId.strip() or reply.data.accountStatus.lower() != "active":
        return "needs_login"
    return "ready"


class _ProjectReply(BaseModel):
    data: list[_Project] | None = None
    error: _Error | None = None
    errors: list[object] = Field(default_factory=list[object])
    ok: bool | None = None


def resolve_twg_binary(binary: str = "twg", *, environment: Mapping[str, str] | None = None) -> str:
    """Find TWG on PATH or in a standard installation directory."""

    if binary != "twg":
        return binary

    search_path = environment.get("PATH", os.defpath) if environment is not None else None
    located = shutil.which("twg", path=search_path)
    if located:
        return located

    for candidate in (
        Path.home() / ".local" / "bin" / "twg",
        Path("/opt/homebrew/bin/twg"),
        Path("/usr/local/bin/twg"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return binary


async def verify_jira_connection(settings: JiraSettings) -> JiraConnectionResult:
    try:
        async with asyncio.timeout(15):
            code, payload = await run_twg_jira(
                "twg",
                "space",
                "get",
                settings.project,
                site=settings.site,
                environment=dict(os.environ, TWG_AGENT_DEFAULTS="1"),
            )
    except FileNotFoundError:
        return JiraConnectionResult(False, "TWG is not available on the Dashboard PATH.")
    except TimeoutError:
        return JiraConnectionResult(False, "The Jira connection check timed out.")
    except (OSError, ValueError):
        return JiraConnectionResult(False, "TWG could not complete the Jira connection check.")
    try:
        reply = _ProjectReply.model_validate_json(payload)
    except ValidationError:
        return JiraConnectionResult(False, "TWG returned an invalid Jira response.")
    if reply.error and reply.error.code in _AUTH_ERRORS:
        return JiraConnectionResult(
            False, f"TWG Jira authentication needs attention ({reply.error.code})."
        )
    if (
        code
        or reply.error
        or reply.errors
        or reply.ok is False
        or [item.key for item in reply.data or ()] != [settings.project]
    ):
        return JiraConnectionResult(
            False,
            f"Cannot read Jira project {settings.project} on {settings.site}. "
            "Check the project key and TWG access.",
        )
    return JiraConnectionResult(
        True, f"Connected to Jira project {settings.project} on {settings.site}."
    )


async def run_twg_jira(
    binary: str,
    namespace: str,
    *arguments: str,
    site: str,
    environment: Mapping[str, str] | None = None,
    max_bytes: int = 1024 * 1024,
) -> tuple[int, bytes]:
    executable = resolve_twg_binary(binary, environment=environment)
    process = await asyncio.create_subprocess_exec(
        executable,
        "jira",
        namespace,
        *arguments,
        "--site",
        site,
        "--output",
        "json",
        "--output-summary",
        "none",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=environment,
    )
    try:
        assert process.stdout is not None
        payload = bytearray()
        while chunk := await process.stdout.read(64 * 1024):
            payload.extend(chunk)
            if len(payload) > max_bytes:
                raise ValueError("Jira response is too large.")
        return await process.wait(), bytes(payload)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
