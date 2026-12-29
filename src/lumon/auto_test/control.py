"""Run-scoped CLI callbacks. Only the worker owns settings and writes receipts."""

import asyncio
import json
import os
import select
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from lumon.auto_test.config import Identifier, Platform
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.evidence import Attachment, archive
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.jira_report import comment_body
from lumon.auto_test.model import ManualCase, ManualStep, PlatformTarget, Record, TestRun, Text
from lumon.auto_test.report import Submission, accept_report, resolve_target
from lumon.auto_test.sources import Sources
from lumon.auto_test.store import RunStore
from lumon.errors import PreflightError
from lumon.tools.storage import file_lock

LIMIT = 1024 * 1024
_DEFAULT_REPLY_TIMEOUT = 90.0
_PREPARE_REPO_TIMEOUT = 300.0


class Progress(Record):
    action: Literal["progress"] = "progress"
    detail: Text
    case_id: str | None = Field(default=None, pattern=r"^TC-[0-9]{3}$")


class PrepareRepo(Record):
    action: Literal["prepare_repo"] = "prepare_repo"
    repository: Identifier


class Submit(Record):
    action: Literal["submit"] = "submit"
    report: JsonValue


ControlRequest = Progress | PrepareRepo | Attachment | Submit
_REQUEST: TypeAdapter[ControlRequest] = TypeAdapter(ControlRequest)


def _endpoint(run_id: UUID) -> Path:
    return Path("/tmp") / f"lumon-test-{run_id}"


def send(run_id: UUID, request: ControlRequest, *, timeout: float | None = None) -> str:
    # Reports travel in memory. A private return pipe prevents lost clients from
    # consuming the acknowledgment for a different request.
    root = _endpoint(run_id)
    payload = request.model_dump_json().encode()
    if len(payload) > LIMIT:
        raise PreflightError("The Auto Test request exceeds 1 MiB.")
    wait_seconds = (
        timeout
        if timeout is not None
        else (_PREPARE_REPO_TIMEOUT if isinstance(request, PrepareRepo) else _DEFAULT_REPLY_TIMEOUT)
    )
    reply = root / uuid4().hex
    try:
        info = root.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PreflightError("Unsafe Auto Test control directory.")
        os.mkfifo(reply, 0o600)
        try:
            with os.fdopen(
                os.open(reply, os.O_RDWR | os.O_NOFOLLOW), "rb", buffering=0
            ) as response:
                with file_lock(root / "send.lock"):
                    fd = os.open(root / "request", os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                    with os.fdopen(fd, "wb", buffering=0) as channel:
                        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
                            raise PreflightError("Invalid Auto Test control pipe.")
                        os.set_blocking(fd, True)
                        # A single large FIFO write can stall the macOS event reader.
                        # Keep the lock for the whole frame and flush each atomic write.
                        frame = reply.name.encode() + b" " + payload + b"\n"
                        for start in range(0, len(frame), select.PIPE_BUF):
                            chunk = frame[start : start + select.PIPE_BUF]
                            if channel.write(chunk) != len(chunk):
                                raise PreflightError("Incomplete Auto Test control request.")
                if not select.select([response], [], [], wait_seconds)[0]:
                    raise PreflightError("Auto Test worker did not acknowledge the request.")
                message = response.read(8192)
        finally:
            reply.unlink(missing_ok=True)
    except OSError:
        raise PreflightError("Auto Test worker unavailable. Check the active run ID.") from None
    if message == b"ok":
        return ""
    if message.startswith(b"ok "):
        return message[3:].decode(errors="replace")
    raise PreflightError(message.decode(errors="replace") or "No Auto Test receipt.")


def _clean(item: JsonValue, redact: TestRedactor) -> JsonValue:
    if isinstance(item, str):
        return redact_diagnostic(item, redact).strip()
    if isinstance(item, list):
        return [_clean(child, redact) for child in item]
    if isinstance(item, dict):
        return {key: _clean(child, redact) for key, child in item.items()}
    return item


@dataclass
class RunControl:
    store: RunStore
    run: TestRun
    issue: JiraIssue
    platforms: frozenset[Platform]
    inbox: Path
    redact: TestRedactor
    targets: frozenset[PlatformTarget] = frozenset()
    sources: Sources | None = None
    _closed: bool = False

    @asynccontextmanager
    async def listen(self) -> AsyncGenerator[None]:
        root = _endpoint(self.run.run_id)
        root.mkdir(mode=0o700)
        path = root / "request"
        try:
            os.mkfifo(path, 0o600)
            reader = asyncio.StreamReader(limit=LIMIT + 64)
            with os.fdopen(os.open(path, os.O_RDWR | os.O_NOFOLLOW), "rb", buffering=0) as pipe:
                transport, _ = await asyncio.get_running_loop().connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(reader), pipe
                )
                worker = asyncio.create_task(self._receive(reader, root))
                try:
                    yield
                finally:
                    self._closed = True
                    transport.close()
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
        finally:
            path.unlink(missing_ok=True)
            (root / "send.lock").unlink(missing_ok=True)
            for child in root.iterdir():
                if stat.S_ISFIFO(child.lstat().st_mode):
                    child.unlink(missing_ok=True)
            root.rmdir()

    async def _receive(self, reader: asyncio.StreamReader, root: Path) -> None:
        while payload := await reader.readline():
            name, _, body = payload.partition(b" ")
            try:
                reply = root / UUID(name.decode()).hex
            except ValueError:
                continue
            try:
                response = await self._apply(_REQUEST.validate_json(body))
            except PreflightError as exc:
                response = redact_diagnostic(str(exc), self.redact).encode()[:500]
            except (OSError, ValueError, RecursionError):
                response = b"Invalid Auto Test request or unreadable evidence."
            try:
                fd = os.open(reply, os.O_WRONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
                with os.fdopen(fd, "wb") as stream:
                    if stat.S_ISFIFO(os.fstat(fd).st_mode):
                        stream.write(response)
            except OSError:
                continue  # Client exited. The receipt remains authoritative.

    def _check_active(self) -> None:
        if self._closed or self.store.stopping(self.run.run_id) or self.run.report:
            raise PreflightError("This run no longer accepts updates.")

    async def _apply(self, request: ControlRequest) -> bytes:
        self._check_active()
        run = self.run
        reply = b"ok"
        if isinstance(request, Progress):
            detail = redact_diagnostic(request.detail, self.redact)[:1200]
            prefix = f"[{request.case_id}] " if request.case_id else ""
            self.store.log(run.run_id, self.redact).append(prefix + detail + "\n")
            updated = run.model_copy(
                update={"detail": detail, "current_case_id": request.case_id, "has_log": True}
            )
        elif isinstance(request, PrepareRepo):
            if self.sources is None:
                raise PreflightError("Repository preparation is unavailable for this run.")
            source = await self.sources.pin(request.repository)
            updated = run.model_copy(update={"revisions": self.sources.revisions})
            payload = json.dumps(
                {**source.revision.model_dump(), "path": str(source.path)},
                ensure_ascii=False,
            )
            reply = b"ok " + payload.encode()
        elif isinstance(request, Attachment):
            if request.platform != "backend":
                if self.platforms and request.platform not in self.platforms:
                    raise PreflightError("Use a configured test platform.")
                target = resolve_target(request.platform, request.target, self.targets)
            else:
                target = request.target
            if target and self.redact(target) != target:
                raise PreflightError("Use a credential-free platform name.")
            request = request.model_copy(update={"target": target})
            evidence = self.store.directory(run.run_id) / "evidence"
            receipt = await archive(run, request, self.inbox, evidence, self.redact)
            if receipt in run.pending_evidence:
                return reply
            updated = run.model_copy(update={"pending_evidence": (*run.pending_evidence, receipt)})
        else:
            try:
                report = Submission.model_validate(_clean(request.report, self.redact))
            except ValidationError as exc:
                error = exc.errors(include_input=False, include_context=False)[0]
                location = ".".join(
                    str(key)
                    for key in error["loc"]
                    if isinstance(key, int)
                    or key in Submission.model_fields
                    or key in ManualCase.model_fields
                    or key in ManualStep.model_fields
                    or key in {"case_id", "mode", "status", "actual"}
                )
                raise PreflightError(
                    f"Invalid report at {location or 'root'} ({error['type']})."
                ) from None
            updated = accept_report(run, report, self.issue, self.platforms, self.targets)
            # Leave the Agent a chance to shorten instructions before saving a final receipt.
            if (
                report.manual_checks
                and len(comment_body(updated, f"Lumon Auto Test run {run.run_id}")) > 30_000
            ):
                raise PreflightError("Shorten the manual cases to fit one complete Jira report.")
        self._check_active()
        self.store.save(updated)
        self.run = updated
        return reply
