"""Run test-owned subprocesses with bounded output and cancellation."""

from __future__ import annotations

import asyncio
import os
import re
import signal
from collections import deque
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from lumon.auto_test.diagnostics import Redact, RunLog, TestRedactor, redact_diagnostic
from lumon.errors import PreflightError

_MAX_LOG_LINE = 64 * 1024
_STOP_TIMEOUT = 5
_DIAGNOSTIC = re.compile(
    r"error:|exception:|fatal:|warning:|timed out|ENOTFOUND|ECONNRESET|EAI_AGAIN", re.I
)


class CommandTimeout(PreflightError):
    """The child was stopped without a confirmed result."""


class CommandFailed(PreflightError):
    """A completed command with a nonzero exit, distinct from cancellation or timeout."""

    def __init__(self, detail: str, code: int, diagnostics: str) -> None:
        super().__init__(detail)
        self.code = code
        self.diagnostics = diagnostics


class ProcessOutput:
    def __init__(self, log: RunLog | None = None, *, redact: Redact | None = None) -> None:
        self.log = log
        self.redact = redact or (log.redact if log is not None else TestRedactor())
        self.tail: deque[str] = deque(maxlen=24)
        self.diagnostics: deque[str] = deque(maxlen=12)
        self.log_error: OSError | PreflightError | None = None

    async def drain(self, stream: asyncio.StreamReader, *, max_output: int | None = None) -> bytes:
        raw = bytearray()
        pending = bytearray()
        dropped = False
        private_key = False
        while chunk := await stream.read(_MAX_LOG_LINE):
            if max_output is not None:
                raw.extend(chunk)
                if len(raw) > max_output:
                    raise PreflightError("The tool returned too much output.")
            lines = chunk.split(b"\n")
            ready: list[str] = []
            for line in lines[:-1]:
                if len(pending) + len(line) > _MAX_LOG_LINE:
                    dropped = True
                if not dropped:
                    pending.extend(line)
                safe, private_key = self._line(pending, dropped=dropped, private_key=private_key)
                if safe is not None:
                    ready.append(safe)
                pending.clear()
                dropped = False
            dropped = dropped or len(pending) + len(lines[-1]) > _MAX_LOG_LINE
            if not dropped:
                pending.extend(lines[-1])
            self._write(ready)
        if pending or dropped:
            safe, _ = self._line(pending, dropped=dropped, private_key=private_key)
            if safe is not None:
                self._write([safe])
        return bytes(raw)

    def _line(
        self, line: bytearray, *, dropped: bool, private_key: bool
    ) -> tuple[str | None, bool]:
        text = line.decode("utf-8", errors="replace")
        if private_key:
            return None, "-----END " not in text
        if "-----BEGIN " in text:
            return "[REDACTED]", "-----END " not in text
        safe = "[Long output line omitted]" if dropped else redact_diagnostic(text, self.redact)
        return safe, False

    def _write(self, lines: list[str]) -> None:
        for line in lines:
            if text := line.strip():
                self.tail.append(text[-400:])
                if _DIAGNOSTIC.search(text):
                    self.diagnostics.append(text[:400])
        if lines and self.log is not None and self.log_error is None:
            try:
                self.log.append("\n".join(lines) + "\n")
            except (OSError, PreflightError) as exc:
                # Drain the pipe even if the log cannot be written.
                self.log_error = exc

    def detail(self, label: str) -> str:
        # Keep the cause ahead of stack frames and the final wrapper error.
        highlights = [line[:240] for line in list(self.diagnostics)[-4:]]
        text = "\n".join(dict.fromkeys([*highlights, *list(self.tail)[-4:]]))
        return f"{label}\n{text}" if text else label

    def evidence(self) -> str:
        return "\n".join(dict.fromkeys([*self.diagnostics, *self.tail]))


def build_environment() -> dict[str, str]:
    # Builds may execute repository scripts. Pass the toolchain environment, not API credentials.
    keys = {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "DEVELOPER_DIR",
        "JAVA_HOME",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "NVM_BIN",
        "SDKROOT",
        "SYSTEMROOT",
    }
    return {key: value for key, value in os.environ.items() if key in keys}


def _signal_group(pid: int, sig: signal.Signals | Literal[0]) -> bool:
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        return False
    return True


async def terminate(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    if not _signal_group(process.pid, sig):
        return
    try:
        async with asyncio.timeout(_STOP_TIMEOUT):
            await process.wait()
            # The shell can exit before its children close their pipes or stop.
            while _signal_group(process.pid, 0):
                await asyncio.sleep(0.05)
    except TimeoutError:
        _signal_group(process.pid, signal.SIGKILL)
        await process.wait()


@asynccontextmanager
async def owned_process(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    read: bool = False,
    write: bool = False,
    stop_signal: signal.Signals = signal.SIGTERM,
    environment: Mapping[str, str] | None = None,
    output: ProcessOutput | None = None,
) -> AsyncGenerator[asyncio.subprocess.Process]:
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=environment,
            start_new_session=True,
            stdin=asyncio.subprocess.PIPE if write else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE if read or output else asyncio.subprocess.DEVNULL,
            stderr=(
                asyncio.subprocess.DEVNULL
                if output is None
                else asyncio.subprocess.PIPE
                if read
                else asyncio.subprocess.STDOUT
            ),
        )
    except OSError as exc:
        raise PreflightError("Could not start a configured Auto Test tool.") from exc
    stream = process.stderr if read else process.stdout
    capture = asyncio.create_task(output.drain(stream)) if output is not None and stream else None
    try:
        yield process
    finally:
        # A timed-out reader can leave stdout paused while the child exits.
        discard = (
            asyncio.create_task(_discard(process.stdout))
            if read and process.stdout is not None and not process.stdout.at_eof()
            else None
        )
        await terminate(process, stop_signal)
        if capture is not None:
            await capture
        if discard is not None:
            await discard


async def _discard(stream: asyncio.StreamReader) -> None:
    while await stream.read(_MAX_LOG_LINE):
        pass


async def command(
    argv: Sequence[str],
    *,
    label: str,
    cwd: Path | None = None,
    read: bool = False,
    timeout: float = 60,
    max_output: int = 1024 * 1024,
    log: RunLog | None = None,
    redact: Redact | None = None,
    environment: Mapping[str, str] | None = None,
) -> bytes:
    output = ProcessOutput(log, redact=redact)
    if log is not None:
        log.append(f"\n{label}\n")
    try:
        async with (
            asyncio.timeout(timeout),
            owned_process(
                argv,
                cwd=cwd,
                read=read,
                environment=build_environment() if environment is None else environment,
                output=output,
            ) as process,
        ):
            captured = (
                await output.drain(process.stdout, max_output=max_output)
                if read and process.stdout is not None
                else b""
            )
            code = await process.wait()
    except TimeoutError as exc:
        raise CommandTimeout(output.detail(f"{label} timed out")) from exc
    except PreflightError as exc:
        raise PreflightError(f"{label}: {exc}") from exc
    if code != 0:
        raise CommandFailed(output.detail(f"{label} failed (exit {code})"), code, output.evidence())
    if output.log_error is not None:
        raise PreflightError(f"{label}: Could not write the Auto Test log.") from output.log_error
    return captured
