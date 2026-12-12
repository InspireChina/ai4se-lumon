"""Run only operator-installed QA fixtures with fixed arguments and scoped cleanup."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, get_args

from pydantic import ValidationError

from lumon.auto_test.config import IDENTIFIER_PATTERN, Identifier, TestEnvironment
from lumon.auto_test.model import Record
from lumon.auto_test.process import command
from lumon.errors import PreflightError


class CleanupError(PreflightError):
    """A possible write remains unresolved. Never try a second creator."""


class _Receipt(Record):
    kind: Literal["existing", "absent", "created", "mock", "unavailable", "clean"]
    reference: Identifier | None = None


def _owned(path: Path, *, directory: bool) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    return (
        expected(info.st_mode)
        and info.st_uid == os.getuid()
        and not info.st_mode & 0o022
        and os.access(path, os.X_OK)
    )


def available_fixtures(root: Path | None) -> dict[str, list[str]]:
    if root is None or not _owned(root, directory=True) or root.resolve() != root:
        return {}
    fixtures: dict[str, list[str]] = {}
    for environment in get_args(TestEnvironment):
        folder = root / environment
        if not _owned(folder, directory=True):
            continue
        try:
            names = sorted(
                item.name
                for item in folder.iterdir()
                if re.fullmatch(IDENTIFIER_PATTERN, item.name) and _owned(item, directory=False)
            )
        except OSError:
            continue
        if names:
            fixtures[environment] = names[:64]
    return fixtures


async def _invoke(script: Path, action: str, tag: str) -> _Receipt:
    try:
        response = await command(
            (str(script), action, tag),
            cwd=script.parent,
            read=True,
            timeout=60,
            max_output=1024,
            label="QA fixture",
        )
        return _Receipt.model_validate_json(response)
    except (PreflightError, ValidationError, OSError):
        # The command's stderr and validation input can contain connection details.
        raise PreflightError("The QA fixture did not confirm its result.") from None


@asynccontextmanager
async def run_fixture(
    root: Path | None, environment: TestEnvironment, name: str, tag: str
) -> AsyncGenerator[tuple[str, bool]]:
    if root is None or name not in available_fixtures(root).get(environment, ()):
        raise PreflightError("No approved fixture for this QA environment.")
    script = root / environment / name
    # Prepare can commit before a timeout or malformed reply. Cleanup must be idempotent
    # and can only affect records owned by this attempt's tag.
    needs_cleanup = True
    try:
        receipt = await _invoke(script, "prepare", tag)
        needs_cleanup = receipt.kind not in {"existing", "absent", "unavailable"}
        if receipt.kind == "unavailable":
            raise PreflightError("The approved fixture found no matching QA data.")
        if not receipt.reference or receipt.kind == "clean":
            raise PreflightError("The QA fixture returned no verified reference.")
        yield receipt.reference, receipt.kind == "mock"
    finally:
        if needs_cleanup:
            try:
                cleanup = await _invoke(script, "cleanup", tag)
                if cleanup.kind != "clean":
                    raise PreflightError("Cleanup was not confirmed.")
            except PreflightError as exc:
                raise CleanupError(f"Check fixture cleanup for {tag}.") from exc
