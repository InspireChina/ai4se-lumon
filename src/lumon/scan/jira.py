"""Publish verified Auto Scan findings as Bugs in the active Jira sprint."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast

from pydantic import AliasChoices, BaseModel, Field, TypeAdapter, ValidationError

from lumon.errors import PreflightError
from lumon.scan.model import ScanFinding, ScanJiraResult, ScanRun
from lumon.tools.safety import sanitize_output
from lumon.tools.twg_jira import run_twg_jira
from lumon.workspace.repository_worktree import PreparedWorktree
from lumon.workspace.settings import JiraSettings

_PAGE_SIZE = 50
_SPRINT_FIELD = "com.pyxis.greenhopper.jira:gh-sprint"
_BUG_FIELDS = "summary,project,issuetype,description"
_ISSUE_KEY = r"^[A-Z][A-Z0-9_]{1,63}-[1-9][0-9]*$"
_UNKNOWN = "Jira Bug creation could not be confirmed. Check Jira before retrying."
_HEADINGS = ("Problem & Impact", "Steps to Reproduce", "Root Cause", "Scan Metadata")
_STANDARD_PRIORITIES = frozenset({"High", "Medium", "Low"})
_CODE_FENCE_LANGUAGES = {
    ".java": "java",
    ".js": "js",
    ".jsx": "jsx",
    ".kt": "kotlin",
    ".m": "objc",
    ".php": "php",
    ".py": "python",
    ".sh": "bash",
    ".sql": "sql",
    ".swift": "swift",
    ".ts": "ts",
    ".tsx": "tsx",
    ".yaml": "yaml",
    ".yml": "yaml",
}


class _Board(BaseModel):
    id: int = Field(gt=0)
    type: str


class _Sprint(BaseModel):
    id: int = Field(gt=0)
    state: str


class _AgilePage[T](BaseModel):
    items: list[T] = Field(validation_alias=AliasChoices("boards", "sprints"))
    startAt: int = Field(ge=0)
    isLast: bool


class _FieldSchema(BaseModel):
    custom: str | None = None


class _CreateField(BaseModel):
    key: str = Field(validation_alias=AliasChoices("fieldId", "key"))
    field_schema: _FieldSchema = Field(alias="schema")
    required: bool = False
    hasDefaultValue: bool | None = None
    operations: list[str] = Field(default_factory=list[str])
    allowedValues: list[dict[str, object]] | None = None


class _CreateFields(BaseModel):
    fields: list[_CreateField]


class _IssueKey(BaseModel):
    key: str = Field(pattern=_ISSUE_KEY)


class _CreatedIssue(BaseModel):
    success: Literal[True]
    issue: _IssueKey


class _Project(BaseModel):
    key: str


class _IssueType(BaseModel):
    name: str


class _Bug(_IssueKey):
    project: _Project
    issuetype: _IssueType
    summary: str
    description: object
    labels: list[str] = Field(default_factory=list[str])


class _SearchResult(BaseModel):
    issues: list[_Bug]


class _PageInfo(BaseModel):
    hasNextPage: bool


class _Error(BaseModel):
    code: str = ""


class _Reply(BaseModel):
    data: object = None
    error: _Error | None = None
    errors: list[object] = Field(default_factory=list[object])
    ok: bool | None = None
    pageInfo: _PageInfo | None = None


@dataclass(frozen=True, slots=True)
class _Destination:
    sprint_id: int
    sprint_field: str
    priorities: frozenset[str] | None = None


class ScanJiraPublisher:
    """Read Jira metadata before writing and verify each returned Bug key."""

    def __init__(self, jira: JiraSettings, board_id: int | None) -> None:
        self.jira = jira
        self.board_id = board_id

    async def publish(
        self,
        run: ScanRun,
        snapshots: Mapping[str, PreparedWorktree],
        *,
        record: Callable[[ScanJiraResult], None],
        check_stop: Callable[[], None],
    ) -> None:
        check_stop()
        try:
            identities = {(finding.repository, finding.issue_id) for finding in run.findings}
            if len(identities) != len(run.findings):
                raise PreflightError(
                    "Several scan findings share the same identifier in a repository."
                )
            destination = await self._destination()
        except PreflightError as exc:
            for finding in run.findings:
                record(_result(finding, "failed", str(exc)))
            return
        for finding in run.findings:
            check_stop()
            await self._publish_finding(
                run, finding, destination, snapshots.get(finding.repository), record, check_stop
            )

    async def _destination(self) -> _Destination:
        boards = await self._pages(
            TypeAdapter(_AgilePage[_Board]),
            "query",
            "--project",
            self.jira.project,
            "--type",
            "scrum",
        )
        board_ids = {board.id for board in boards if board.type == "scrum"}
        if self.board_id is not None:
            if self.board_id not in board_ids:
                raise PreflightError(
                    "The configured Scrum board is unavailable for this Jira project."
                )
            board_ids = {self.board_id}
        active: set[int] = set()
        for board in sorted(board_ids):
            sprints = await self._pages(
                TypeAdapter(_AgilePage[_Sprint]),
                "sprints",
                "query",
                "--board-id",
                str(board),
                "--state",
                "active",
            )
            active.update(sprint.id for sprint in sprints if sprint.state == "active")
        if len(active) != 1:
            raise PreflightError(
                f"Jira returned {len(active)} active sprints. Auto Scan needs exactly one."
            )

        reply = await self._call(
            "workitem", "field", "create-metadata", "--space", self.jira.project, "--type", "Bug"
        )
        fields = _validated(TypeAdapter(_CreateFields), reply.data).fields
        sprint_fields = [
            field.key
            for field in fields
            if field.field_schema.custom == _SPRINT_FIELD
            and "set" in field.operations
            and re.fullmatch(r"customfield_[0-9]+", field.key)
        ]
        if len(sprint_fields) != 1:
            raise PreflightError("Jira does not offer a Sprint field when creating a Bug.")
        priorities = _discover_priorities(fields)
        supplied = {"summary", "description", "project", "issuetype", sprint_fields[0]}
        if priorities is None or priorities:
            supplied.add("priority")
        if any(
            field.required and not field.hasDefaultValue and field.key not in supplied
            for field in fields
        ):
            raise PreflightError(
                "Jira requires an additional field to create Bugs in this project."
            )
        return _Destination(next(iter(active)), sprint_fields[0], priorities)

    async def _pages[T](self, adapter: TypeAdapter[_AgilePage[T]], *args: str) -> list[T]:
        items: list[T] = []
        for _ in range(20):
            reply = await self._call(
                "board", *args, "--start-at", str(len(items)), "--max-results", str(_PAGE_SIZE)
            )
            page = _validated(adapter, reply.data)
            if page.startAt != len(items) or len(page.items) > _PAGE_SIZE:
                break
            items.extend(page.items)
            if page.isLast:
                return items
            if not page.items:
                break
        raise PreflightError("Jira returned an incomplete board or sprint list.")

    async def _publish_finding(
        self,
        run: ScanRun,
        finding: ScanFinding,
        destination: _Destination,
        snapshot: PreparedWorktree | None,
        record: Callable[[ScanJiraResult], None],
        check_stop: Callable[[], None],
    ) -> None:
        try:
            existing = await self._existing(finding)
        except PreflightError as exc:
            record(_result(finding, "failed", str(exc)))
            return
        if existing is not None:
            record(
                self._with_key(
                    _result(finding, "existing", "Reused an existing Jira Bug."), existing
                )
            )
            return

        # Jira search can lag behind creation. A recorded key rules out a second create.
        for previous in run.jira_results:
            if (previous.repository, previous.finding_id) == (
                finding.repository,
                finding.issue_id,
            ) and previous.jira_key:
                record(previous.model_copy(update={"detail": _UNKNOWN, "status": "unknown"}))
                return
        check_stop()
        pending = _result(finding, "unknown", _UNKNOWN)
        record(pending)
        try:
            key = await self._create(run, finding, destination, snapshot)
        except PreflightError as exc:
            record(pending.model_copy(update={"detail": f"{_UNKNOWN} {exc}"}))
            return
        created = self._with_key(pending, key)
        record(created)
        try:
            await self._verify_created(key, run, finding, destination)
        except PreflightError as exc:
            record(created.model_copy(update={"status": "failed", "detail": str(exc)}))
            return
        record(
            created.model_copy(
                update={
                    "status": "created",
                    "sprint_id": destination.sprint_id,
                    "detail": "Created and verified in the active sprint.",
                }
            )
        )

    async def _existing(self, finding: ScanFinding) -> str | None:
        # Search both historical label formats and the Finding ID in the description.
        identity = json.dumps([finding.repository, finding.issue_id], ensure_ascii=False)
        label = "lumon-finding-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        issue_id = re.sub(r"[^A-Za-z0-9_-]", " ", finding.issue_id).strip()
        legacy_label = "lumon-finding-" + re.sub(r"[^a-z0-9_-]", "-", finding.issue_id.lower())
        filters = [f'labels in ("{label}", "{legacy_label}")']
        if issue_id:
            filters.append("text ~ " + json.dumps(f'"{issue_id}"'))
        query = f"project = {self.jira.project} AND issuetype = Bug AND ({' OR '.join(filters)})"
        reply = await self._call(
            "workitem",
            "query",
            "--jql",
            query,
            "--fields",
            f"{_BUG_FIELDS},labels",
            "--limit",
            str(_PAGE_SIZE),
        )
        issues = _validated(TypeAdapter(_SearchResult), reply.data).issues
        if len(issues) >= _PAGE_SIZE or (reply.pageInfo and reply.pageInfo.hasNextPage):
            raise PreflightError("The Jira duplicate check returned an incomplete result.")
        matches: list[str] = []
        for bug in issues:
            self._check_bug(bug, bug.key)
            description = _description_text(bug.description)
            if _has_marker(description, "Finding ID", finding.issue_id) and _has_repository(
                description, finding.repository
            ):
                matches.append(bug.key)
            elif label in bug.labels:
                raise PreflightError(
                    "An existing Jira Bug has the finding label but different evidence."
                )
        if len(matches) > 1:
            raise PreflightError(
                "Several Jira Bugs match this finding. Auto Scan could not choose one."
            )
        return next(iter(matches), None)

    async def _create(
        self,
        run: ScanRun,
        finding: ScanFinding,
        destination: _Destination,
        snapshot: PreparedWorktree | None,
    ) -> str:
        with TemporaryDirectory(prefix="lumon-scan-jira-") as temporary:
            path = Path(temporary) / "description.md"
            try:
                path.write_text(_description(run, finding, snapshot), encoding="utf-8")
                path.chmod(0o600)
            except OSError as exc:
                raise PreflightError("Lumon could not prepare the Jira Bug description.") from exc
            args = [
                "workitem",
                "create",
                "--space",
                self.jira.project,
                "--type",
                "Bug",
                "--summary",
                _summary(finding),
                "--description-file",
                str(path),
                "--description-format",
                "markdown",
            ]
            priority = _priority_for(finding.severity, destination.priorities)
            if priority is not None:
                args.extend(["--priority", priority])
            args.extend(
                ["--fields-json", json.dumps({destination.sprint_field: destination.sprint_id})]
            )
            reply = await self._call(*args)
        key = _validated(TypeAdapter(_CreatedIssue), reply.data).issue.key
        self._check_project(key)
        return key

    async def _get_bug(self, key: str, sprint_field: str) -> tuple[_Bug, dict[str, object]]:
        self._check_project(key)
        fields = f"{_BUG_FIELDS},{sprint_field}"
        reply = await self._call("workitem", "get", key, "--fields", fields)
        rows = _validated(TypeAdapter(list[dict[str, object]]), reply.data)
        if len(rows) != 1:
            raise PreflightError("Jira did not return the expected Bug for verification.")
        bug = _validated(TypeAdapter(_Bug), rows[0])
        self._check_bug(bug, key)
        return bug, rows[0]

    async def _verify_created(
        self, key: str, run: ScanRun, finding: ScanFinding, destination: _Destination
    ) -> None:
        bug, payload = await self._get_bug(key, destination.sprint_field)
        text = _description_text(bug.description)
        headings = [text.find(heading) for heading in _HEADINGS]
        if (
            bug.summary != _summary(finding)
            or not _has_marker(text, "Finding ID", finding.issue_id)
            or not _has_marker(text, "Run ID", run.run_id)
            or not all(position >= 0 for position in headings)
            or headings != sorted(headings)
            or len(set(headings)) != len(headings)
            or not _has_repository(text, finding.repository)
        ):
            raise PreflightError("The created Jira Bug did not match the expected finding details.")
        sprints = _validated(TypeAdapter(list[_Sprint]), payload.get(destination.sprint_field, []))
        if not any(
            sprint.id == destination.sprint_id and sprint.state == "active" for sprint in sprints
        ):
            raise PreflightError("The created Jira Bug was not verified in the active sprint.")

    def _check_project(self, key: str) -> None:
        if key.rsplit("-", 1)[0] != self.jira.project:
            raise PreflightError("Jira returned an issue outside the configured project.")

    def _check_bug(self, bug: _Bug, key: str) -> None:
        self._check_project(key)
        if bug.key != key or bug.project.key != self.jira.project or bug.issuetype.name != "Bug":
            raise PreflightError("Jira returned a card outside the configured Bug project.")

    def _with_key(self, result: ScanJiraResult, key: str) -> ScanJiraResult:
        return result.model_copy(
            update={"jira_key": key, "jira_url": f"https://{self.jira.site}/browse/{key}"}
        )

    async def _call(self, namespace: str, *args: str) -> _Reply:
        try:
            async with asyncio.timeout(30):
                code, output = await run_twg_jira(
                    "twg",
                    namespace,
                    *args,
                    site=self.jira.site,
                    environment=dict(os.environ, TWG_AGENT_DEFAULTS="1"),
                )
        except FileNotFoundError as exc:
            raise PreflightError("TWG is unavailable on the Auto Scan worker.") from exc
        except (OSError, TimeoutError, ValueError) as exc:
            raise PreflightError("TWG could not complete the Auto Scan Jira request.") from exc
        try:
            reply = _Reply.model_validate_json(output, strict=True)
        except ValidationError as exc:
            raise PreflightError("TWG returned an invalid Auto Scan Jira response.") from exc
        if reply.error and reply.error.code in {
            "AUTH_INVALID",
            "AUTH_REQUIRED",
            "AUTH_MISSING",
            "AUTH_EXPIRED",
        }:
            raise PreflightError("TWG Jira authentication needs attention.")
        if code or reply.error or reply.errors or reply.ok is False:
            raise PreflightError(
                "Jira did not confirm the Auto Scan request. Check the project and TWG access."
            )
        return reply


def _validated[T](adapter: TypeAdapter[T], value: object) -> T:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError as exc:
        raise PreflightError("TWG returned incomplete Jira information for Auto Scan.") from exc


def _result(
    finding: ScanFinding, status: Literal["created", "existing", "failed", "unknown"], detail: str
) -> ScanJiraResult:
    return ScanJiraResult(
        repository=finding.repository, finding_id=finding.issue_id, status=status, detail=detail
    )


def _description_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(_description_text(item) for item in cast(list[object], value))
    if isinstance(value, dict):
        node = cast(dict[str, object], value)
        return _description_text(node.get("text", node.get("content")))
    return ""


def _has_repository(text: str, repository: str) -> bool:
    # Historical descriptions can use localized headings and full-width punctuation.
    return re.search(rf"(?<![\w.-]){re.escape(repository)}(?![\w.-])", text) is not None


def _has_marker(text: str, name: str, value: str) -> bool:
    pattern = rf"{re.escape(name)}[：:]\s*(?:\*\*\s*)?`?{re.escape(value)}(?=`|\s|$)"
    return re.search(pattern, text) is not None


def _discover_priorities(fields: list[_CreateField]) -> frozenset[str] | None:
    for field in fields:
        if field.key != "priority":
            continue
        if not field.allowedValues:
            return None
        names: set[str] = set()
        for option in field.allowedValues:
            name = option.get("name") or option.get("value")
            if isinstance(name, str) and name.strip():
                names.add(name.strip())
        return frozenset(names)
    return None


def _priority_for(severity: str, allowed: frozenset[str] | None) -> str | None:
    if severity not in _STANDARD_PRIORITIES:
        return None
    if allowed is None:
        return severity
    for name in sorted(allowed):
        if name.lower() == severity.lower():
            return name
    return None


def _summary(finding: ScanFinding) -> str:
    clean = " ".join(finding.title.replace("\x00", "").split())
    clean = re.sub(r"^(?:\[Lumon\]\s*)+", "", clean, flags=re.I)
    repository = " ".join(finding.repository.replace("\x00", "").split())
    if repository and repository.lower() != "unknown":
        clean = re.sub(rf"^(?:\[{re.escape(repository)}\]\s*)+", "", clean, flags=re.I)
        return f"[Lumon] [{repository}] {clean or 'Auto Scan finding'}"[:255]
    return f"[Lumon] {clean or 'Auto Scan finding'}"[:255]


def _format_criterion(item: str) -> str:
    cleaned = item.strip()
    if cleaned.startswith("- "):
        cleaned = cleaned[2:].strip()
    match = re.match(r"^(?:\*\*)?(AC-?\d+)(?:\*\*)?\s*[:：-]\s*(.+)$", cleaned, flags=re.I)
    if match:
        return f"- **{match.group(1).upper()}:** {match.group(2).strip()}"
    return f"- {cleaned}"


def _format_location(entry: str) -> str:
    cleaned = entry.strip()
    if cleaned.startswith("- "):
        cleaned = cleaned[2:].strip()
    if ":" in cleaned and not cleaned.startswith("`"):
        repo, rest = cleaned.split(":", 1)
        if repo.strip() and rest.strip():
            return f"- `{repo.strip()}`: {rest.strip()}"
    return f"- {cleaned}"


def _code_fence_language(file_path: str) -> str:
    return _CODE_FENCE_LANGUAGES.get(Path(file_path).suffix.lower(), "")


def _description(run: ScanRun, finding: ScanFinding, snapshot: PreparedWorktree | None) -> str:
    unknown = "Not established by the scan"
    started = run.started_at.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    steps_body = finding.trigger or unknown
    if finding.actual_behavior:
        steps_body = f"{steps_body}\n\n**Actual Behavior:** {finding.actual_behavior}"

    locations = list(finding.key_locations)
    if not locations and finding.file:
        line_part = f" (`{finding.line_range}`)" if finding.line_range else ""
        locations = [f"`{finding.repository}`: `{finding.file}`{line_part}"]
    locations_block = (
        "**Key Locations:**\n" + "\n".join(_format_location(item) for item in locations)
        if locations
        else ""
    )

    snippet = finding.code_snippet.replace("\x00", "").strip()
    ticks = "`" * max(3, 1 + max((len(match) for match in re.findall(r"`+", snippet)), default=0))
    language = _code_fence_language(finding.file)
    snippet_block = f"{ticks}{language}\n{snippet}\n{ticks}" if snippet else ""

    repository_line = (
        f"`{finding.repository}` (`{snapshot.branch}` @ `{snapshot.revision}`)"
        if snapshot
        else f"`{finding.repository}`"
    )
    criteria_block = (
        "## Expected Behavior & Acceptance Criteria\n\n"
        + "\n".join(_format_criterion(item) for item in finding.acceptance_criteria)
        if finding.acceptance_criteria
        else ""
    )
    fix_block = f"## Suggested Fix\n\n{finding.suggestion}" if finding.suggestion else ""

    fragments = [
        f"## {_HEADINGS[0]}\n\n{finding.impact or unknown}",
        f"## {_HEADINGS[1]}\n\n{steps_body}",
        criteria_block,
        f"## {_HEADINGS[2]}\n\n{finding.root_cause or unknown}",
        locations_block,
        snippet_block,
        fix_block,
        f"## {_HEADINGS[3]}\n\n"
        f"- **Repository:** {repository_line}\n"
        f"- **Severity:** {finding.severity}\n"
        "- **Verification:** Static review only (no runtime reproduction or tests executed)\n"
        f"- **Scan:** {started} (lookback {run.lookback_days} days)\n"
        f"- **Finding ID:** `{finding.issue_id}`\n"
        f"- **Run ID:** `{run.run_id}`",
    ]
    return sanitize_output("\n\n".join(fragment for fragment in fragments if fragment)).replace(
        "\x00", ""
    )
