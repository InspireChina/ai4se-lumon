"""Owner-only JSON receipts for Auto Scan history."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import cast

from lumon.errors import InvalidInputError, PreflightError
from lumon.scan.issues import with_issue_reviews
from lumon.scan.model import ScanFinding, ScanRun
from lumon.workspace.layout import WorkspaceLayout

_RUN_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ScanRunStore:
    """Persist and list scan receipts without putting them in user state."""

    def path_for(self, workspace: Path, run_id: str) -> Path:
        """Return a safe run directory under the Workspace control tree."""

        if _RUN_ID.fullmatch(run_id) is None:
            raise PreflightError("Auto Scan run ID contains unsafe characters.")
        return WorkspaceLayout.from_root(workspace).scan_runs_dir / run_id

    def save(self, workspace: Path, run: ScanRun) -> None:
        """Atomically write one non-sensitive run receipt."""

        directory = self.path_for(workspace, run.run_id)
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        _atomic_write(directory / "run.json", run.as_payload())

    def initialize_control(self, workspace: Path, run_id: str) -> None:
        """Create the stop handshake before the running receipt is visible."""

        directory = self.path_for(workspace, run_id)
        expected_parent = workspace.resolve() / "lumon" / "runs" / "scans"
        if directory.is_symlink() or directory.resolve().parent != expected_parent:
            raise PreflightError("Auto Scan control directory is outside this Workspace.")
        directory.mkdir(parents=True, exist_ok=True)
        _secure_directory(directory)
        _atomic_write(directory / "control.json", {"stopping": False})

    def stop_requested(self, workspace: Path, run_id: str) -> bool | None:
        """Return None when the worker does not support the stop handshake."""

        path = self.path_for(workspace, run_id) / "control.json"
        try:
            payload: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        stopping: object = cast(dict[str, object], payload).get("stopping")
        return stopping if isinstance(stopping, bool) else None

    def request_stop(self, workspace: Path, run_id: str) -> None:
        """Ask the owning worker to cancel its current Agent task."""

        directory = self.path_for(workspace, run_id)
        expected_parent = workspace.resolve() / "lumon" / "runs" / "scans"
        if directory.is_symlink() or directory.resolve().parent != expected_parent:
            raise PreflightError("Auto Scan control directory is outside this Workspace.")
        if self.stop_requested(workspace, run_id) is None:
            raise PreflightError("This Auto Scan does not support stopping; wait for it to finish.")
        _atomic_write(directory / "control.json", {"stopping": True})

    def save_repository_baselines(
        self, workspace: Path, run_id: str, payload: Mapping[str, object]
    ) -> None:
        """Atomically persist non-sensitive Repository preparation evidence."""

        directory = self.path_for(workspace, run_id)
        expected_parent = workspace.resolve() / "lumon" / "runs" / "scans"
        if directory.is_symlink() or directory.resolve().parent != expected_parent:
            raise PreflightError("Auto Scan receipt directory is outside this Workspace.")
        _atomic_write(directory / "repository-baselines.json", payload)

    def load(self, workspace: Path, run_id: str) -> ScanRun:
        """Read one scan receipt."""

        path = self.path_for(workspace, run_id) / "run.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            run = ScanRun.from_payload(payload)
            if (path.parent / "reports.expired").is_file():
                return replace(run, html_path=None, pdf_path=None)
            return run
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise PreflightError(f"Unable to read Auto Scan run: {path}") from exc

    def list(self, workspace: Path) -> tuple[ScanRun, ...]:
        """Return valid history entries newest first."""

        directory = WorkspaceLayout.from_root(workspace).scan_runs_dir
        if not directory.is_dir():
            return ()
        runs: list[ScanRun] = []
        for path in directory.iterdir():
            if not path.is_dir() or _RUN_ID.fullmatch(path.name) is None:
                continue
            try:
                runs.append(self.load(workspace, path.name))
            except PreflightError:
                continue
        return tuple(sorted(runs, key=lambda run: run.started_at, reverse=True))

    def artifact_path(self, workspace: Path, run_id: str, kind: str) -> Path:
        """Resolve one generated report artifact without allowing traversal."""

        filename = {"html": "report.html", "pdf": "report.pdf"}.get(kind)
        if filename is None:
            raise PreflightError("Unknown Auto Scan artifact.")
        run = self.load(workspace, run_id)
        expected = run.html_path if kind == "html" else run.pdf_path
        if expected != filename:
            raise PreflightError("Auto Scan artifact is not available.")
        path = self.path_for(workspace, run_id) / filename
        if not path.is_file():
            raise PreflightError("Auto Scan artifact is not available.")
        return path

    def ignore_finding(self, workspace: Path, run_id: str, finding_index: int) -> None:
        """Persist an idempotent triage choice without rewriting scan evidence."""

        run = self.load(workspace, run_id)
        if not 0 <= finding_index < len(run.findings):
            raise InvalidInputError("Auto Scan finding does not exist in this run.")
        path = self._ignore_path(workspace, run, finding_index, run.findings[finding_index])
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PreflightError("Unable to prepare Auto Scan issue choices.") from exc
        _secure_directory(path.parent)
        _atomic_write(path, {"ignored": True})

    def with_ignored_findings(
        self, workspace: Path, runs: tuple[ScanRun, ...]
    ) -> tuple[ScanRun, ...]:
        """Overlay recheck and triage states; keep the stored receipts unchanged."""

        visible_runs: list[ScanRun] = []
        for run in runs:
            findings: list[ScanFinding] = []
            for index, finding in enumerate(run.findings):
                if self._ignore_path(workspace, run, index, finding).is_file():
                    finding = replace(finding, issue_status="ignored")
                findings.append(finding)
            visible_runs.append(replace(run, findings=tuple(findings)))
        return with_issue_reviews(tuple(visible_runs))

    def _ignore_path(self, workspace: Path, run: ScanRun, index: int, finding: ScanFinding) -> Path:
        issue_id = finding.issue_id.strip()
        identity = json.dumps(
            [
                finding.repository,
                issue_id if issue_id and issue_id != "untracked" else [run.run_id, index],
            ]
        )
        digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return WorkspaceLayout.from_root(workspace).scan_runs_dir / ".ignored" / f"{digest}.json"


def _atomic_write(path: Path, payload: Mapping[str, object]) -> None:
    temporary: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        path.chmod(0o600)
    except OSError as exc:
        raise PreflightError(f"Unable to write Auto Scan receipt: {path}") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _secure_directory(path: Path) -> None:
    try:
        path.chmod(0o700)
    except OSError as exc:
        raise PreflightError(f"Unable to secure Auto Scan receipt directory: {path}") from exc
