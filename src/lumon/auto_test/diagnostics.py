"""Redact Auto Test text and retain a bounded log for the operator."""

from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable, Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import unquote, urlsplit

from lumon.auto_test.config import AutoTestSettings, SavedLoginProfile
from lumon.errors import PreflightError
from lumon.observability import redact_text
from lumon.tools.safety import sanitize_output

MAX_LOG_BYTES = 256 * 1024
_QA_VARIABLE = re.compile(r"\bLUMON_QA_[A-Z0-9_]+\b", re.I)
_QA_ASSIGNMENT = re.compile(
    r"""(?i)\bLUMON_QA_[A-Z0-9_]+["']?\s*[:=]\s*"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s,;]+)"""
)
_TERMINAL_CONTROL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
_SENSITIVE_ARGUMENT = re.compile(
    r"""(?i)(--[\w-]*(?:password|passwd|token|secret|api[-_]?key|webhook)\s+)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s]+)"""
)
_QUOTED_SECRET = re.compile(
    r"""(?i)((?:password|passwd|token|secret|api[-_ ]?key|webhook)["']?\s*[:=]\s*)"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')"""
)
_URL_QUERY = re.compile(r"(\b(?:https?|wss?)://[^\s?'\"<>#]+)[?#][^\s'\"<>]*", re.I)
_FIXTURE_SLOT = re.compile(r"\{\{[ \t]*fixture[ \t]*\}\}?", re.I)
_ID_SLOT = re.compile(rf"(?<=[=/]){_FIXTURE_SLOT.pattern}", re.I)
_CJK_SLOT = re.compile(
    rf"(?:(?<=[\u3400-\u9fff])[ \t]+)?{_FIXTURE_SLOT.pattern}(?:[ \t]+(?=[\u3400-\u9fff]))?",
    re.I,
)

Redact = Callable[[str], str]


def report_text(text: str) -> str:
    """Describe unbound data in reports, including older templates missing a closing brace."""
    if not _FIXTURE_SLOT.search(text):
        return text
    if _FIXTURE_SLOT.fullmatch(text.strip()):
        return "Test data not assigned"
    # Keep incomplete paths and key/value pairs recognisable without inventing an ID.
    text = _ID_SLOT.sub("…", text)
    if re.search(r"[\u3400-\u9fff]", text):
        label = "测试数据" if re.search(r"[测试据资开验录确认问该态]", text) else "測試資料"
        return _CJK_SLOT.sub(label, text)
    return _FIXTURE_SLOT.sub("the test record", text)


class TestRedactor:
    def __init__(
        self,
        *,
        qa_values: tuple[str, ...] = (),
        passwords: tuple[str, ...] = (),
        commands: tuple[str, ...] = (),
    ) -> None:
        self.qa_values = (*qa_values, *passwords)
        self.passwords = passwords
        restricted = {
            part
            for value in (*self.qa_values, *commands)
            for part in (value, *value.splitlines())
            if part
        }
        restricted.update(
            json.dumps(value, ensure_ascii=ascii_only)[1:-1]
            for value in self.qa_values
            if value
            for ascii_only in (True, False)
        )
        patterns = [re.escape(value) for value in sorted(restricted, key=len, reverse=True)]
        self._restricted = re.compile("|".join(patterns)) if patterns else None

    def __call__(self, text: str) -> str:
        text = _TERMINAL_CONTROL.sub("", text.replace("\r\n", "\n").replace("\r", "\n"))
        if self._restricted is not None:
            text = self._restricted.sub("[REDACTED]", text)
        text = _QA_VARIABLE.sub("[REDACTED]", _QA_ASSIGNMENT.sub("[REDACTED]", text))
        text = _SENSITIVE_ARGUMENT.sub(r"\1[REDACTED]", text)
        text = _QUOTED_SECRET.sub(r"\1[REDACTED]", text)
        return sanitize_output(redact_text(text))

    @classmethod
    def from_settings(
        cls,
        settings: AutoTestSettings,
        environment: Mapping[str, str],
        *,
        include_usernames: bool = True,
    ) -> TestRedactor:
        qa_values = tuple(
            value for name, value in environment.items() if name.startswith("LUMON_QA_") and value
        )
        accounts = tuple(
            account
            for profile in settings.platforms or ()
            for env in profile.environments
            for account in env.accounts
            if isinstance(account, SavedLoginProfile)
        )
        usernames = tuple(account.username for account in accounts) if include_usernames else ()
        password_variables = {
            account.password_variable
            for profile in settings.platforms or ()
            for env in profile.environments
            for account in env.accounts
        }
        downloads = tuple(
            env.fetch_url.get_secret_value()
            for p in settings.platforms or ()
            for env in p.environments
            if env.fetch_url
        )
        passwords = (
            *downloads,
            *(unquote(token) for url in downloads if (token := urlsplit(url).password)),
            *(account.password.get_secret_value() for account in accounts if account.password),
            *(environment[name] for name in password_variables if environment.get(name)),
        )
        commands = tuple(
            command
            for profile in settings.platforms or ()
            for env in profile.environments
            for command in (env.startup_command, env.build_command)
            if command
        )
        return cls(qa_values=(*qa_values, *usernames), passwords=passwords, commands=commands)


def redact_diagnostic(text: str, redact: Redact) -> str:
    return _URL_QUERY.sub(r"\1?[REDACTED]", redact(text))


def diagnostic_detail(label: str, error: BaseException, redact: Redact) -> str:
    detail = redact_diagnostic(str(error), redact).strip()
    if not detail:
        detail = "Time limit reached." if isinstance(error, TimeoutError) else type(error).__name__
    return f"{label}: {detail}"[:3000]


class RunLog:
    def __init__(self, path: Path, redact: Redact) -> None:
        self.path = path
        self.redact = redact

    def exists(self) -> bool:
        try:
            info = self.path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISREG(info.st_mode) and info.st_size > 0

    def read(self) -> str:
        text = self._read().decode("utf-8", errors="replace")
        return report_text(redact_diagnostic(text, self.redact))

    def _read(self) -> bytes:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise PreflightError("The Auto Test log is unavailable.")
                return stream.read(MAX_LOG_BYTES)
        except FileNotFoundError:
            return b""
        except OSError as exc:
            raise PreflightError("The Auto Test log is unavailable.") from exc

    def append(self, text: str) -> None:
        safe = report_text(redact_diagnostic(text, self.redact)).encode()
        contents = self._read() + safe
        if len(contents) > MAX_LOG_BYTES:
            marker = b"[Earlier output omitted]\n"
            tail = contents[-(MAX_LOG_BYTES - len(marker)) :]
            _, _, tail = tail.partition(b"\n")
            contents = marker + tail
        with NamedTemporaryFile(dir=self.path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(contents)
                stream.close()
                temporary.replace(self.path)
            finally:
                temporary.unlink(missing_ok=True)
