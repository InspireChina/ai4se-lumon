"""Private, sanitized workflow drafts ordered by their start time."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from lumon.errors import PreflightError
from lumon.flows.catalog import validate_flow_id
from lumon.observability import redact_text
from lumon.tools.safety import sanitize_output
from lumon.tools.storage import atomic_write


class FlowRun(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    run_id: str = Field(pattern=r"^[0-9]{20}-[0-9a-f]{32}$")
    flow_id: str
    status: Literal["running", "completed", "failed"]
    started_at: datetime
    finished_at: datetime | None = None
    output_markdown: str = ""
    diagnostic: str = ""

    @field_validator("output_markdown", "diagnostic")
    @classmethod
    def sanitize(cls, text: str) -> str:
        return sanitize_output(redact_text(text))


class FlowRunStore:
    def __init__(self, workspace: Path, flow_id: str) -> None:
        validate_flow_id(flow_id)
        self.flow_id = flow_id
        self.directory = workspace.resolve() / "lumon" / "runs" / "flows" / flow_id
        if self.directory.resolve() != self.directory:
            raise PreflightError("Unsafe Workflow receipt directory.")

    def start(self) -> FlowRun:
        now = datetime.now(UTC)
        run = FlowRun(
            run_id=now.strftime("%Y%m%d%H%M%S%f") + "-" + uuid4().hex,
            flow_id=self.flow_id,
            status="running",
            started_at=now,
        )
        self._save(run)
        return run

    def finish(self, run: FlowRun, *, output: str = "", diagnostic: str = "") -> FlowRun:
        finished = FlowRun(
            run_id=run.run_id,
            flow_id=run.flow_id,
            started_at=run.started_at,
            finished_at=datetime.now(UTC),
            status="failed" if diagnostic else "completed",
            output_markdown=output,
            diagnostic=diagnostic,
        )
        self._save(finished)
        return finished

    def _save(self, run: FlowRun) -> None:
        path = self.directory / f"{run.run_id}.json"
        if (
            run.flow_id != self.flow_id
            or path.resolve().parent != self.directory
            or path.is_symlink()
        ):
            raise PreflightError("Unsafe Workflow receipt path.")
        atomic_write(path, run.model_dump_json().encode())

    def latest(self) -> FlowRun | None:
        path = max(self.directory.glob("*.json"), default=None)
        if path is None:
            return None
        return self._read(path)

    def prune(self, before: datetime, *, apply: bool) -> int:
        """Keep the 50 newest completed drafts as well as all unfinished runs."""
        kept = 0
        expired = 0
        for path in sorted(self.directory.glob("*.json"), reverse=True):
            try:
                run = self._read(path)
            except PreflightError:
                continue
            if run.status == "running" or not run.finished_at or not run.finished_at.tzinfo:
                continue
            kept += 1
            if kept <= 50 or run.finished_at >= before or path.stat().st_nlink != 1:
                continue
            if apply:
                path.unlink()
            expired += 1
        return expired

    def _read(self, path: Path) -> FlowRun:
        try:
            if path.is_symlink() or not path.is_file():
                raise PreflightError("Unsafe Workflow receipt path.")
            run = FlowRun.model_validate_json(path.read_bytes())
        except (OSError, ValidationError) as exc:
            raise PreflightError("Unable to read Workflow receipt.") from exc
        if run.flow_id != self.flow_id or run.run_id != path.stem:
            raise PreflightError("Workflow receipt does not match its path.")
        return run
