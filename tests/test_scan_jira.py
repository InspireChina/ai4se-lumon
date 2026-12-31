"""Verify TWG discovery and Auto Scan Jira publication."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from lumon.auto_test.jira import TestJira as AutoTestJira
from lumon.scan.jira import ScanJiraPublisher
from lumon.scan.model import JiraBugDraft, ScanFinding, ScanJiraResult, ScanRun
from lumon.tools.twg_jira import resolve_twg_binary, run_twg_jira, verify_jira_connection
from lumon.workspace.repository_worktree import PreparedWorktree
from lumon.workspace.settings import JiraSettings

_JIRA = JiraSettings("example.atlassian.net", "TEST")
_SPRINT_FIELD = "customfield_12345"
_SPRINT_SCHEMA = "com.pyxis.greenhopper.jira:gh-sprint"


def _run() -> ScanRun:
    finding = ScanFinding(
        title="Counter resets",
        severity="Medium",
        repository="app",
        impact="The counter resets during a valid update.",
        trigger="1. Open a saved record.\n2. Edit and save the record.",
        file="src/counter.py",
        line_range="10-12",
        code_snippet="value = 0",
        suggestion="Use the saved count.",
        root_cause="- **Reinitialization**: The edit path resets the counter to zero.",
        actual_behavior="The saved counter resets to 0 instead of keeping its prior value.",
        acceptance_criteria=(
            "AC1: Editing an existing record preserves its saved counter.",
            "AC2: New records still initialize the counter to 0.",
        ),
        key_locations=("app: src/counter.py (10-12)",),
        issue_id="SCAN-APP-COUNTER",
        jira_draft=JiraBugDraft(
            title="[Lumon] 編輯記錄時計數歸零",
            impact="編輯已儲存的記錄時，計數會歸零。",
            trigger="編輯已儲存的記錄。",
            root_cause="編輯流程會重新初始化計數。",
            suggestion="讀取已儲存的計數。",
        ),
    )
    return replace(ScanRun.start("scan-run", 7), findings=(finding,))


def _reply(data: object, **metadata: object) -> tuple[int, bytes]:
    return 0, json.dumps({"data": data, **metadata}).encode()


def _fields() -> dict[str, list[dict[str, object]]]:
    return {
        "fields": [
            {"fieldId": "summary", "required": True, "schema": {}, "operations": ["set"]},
            {"key": _SPRINT_FIELD, "schema": {"custom": _SPRINT_SCHEMA}, "operations": ["set"]},
        ],
    }


@pytest.fixture
def local_twg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    executable = tmp_path / ".local" / "bin" / "twg"
    executable.parent.mkdir(parents=True)
    executable.write_text(
        """#!/bin/sh
case "$2 $3" in
    'space get') printf '%s' '{"data":[{"key":"TEST"}]}' ;;
    'board query') printf '%s' '{"data":{"boards":[],"startAt":0,"isLast":true}}' ;;
    'workitem get') printf '%s' '{"data":[{"key":"TEST-1","status":{"name":"Ready"}}]}' ;;
    *) exit 1 ;;
esac
""",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


def test_resolve_twg_binary_uses_local_install_and_preserves_explicit_path(local_twg: Path) -> None:
    assert resolve_twg_binary() == str(local_twg)
    assert resolve_twg_binary("/custom/bin/twg") == "/custom/bin/twg"


@pytest.mark.usefixtures("local_twg")
def test_run_twg_jira_uses_the_subprocess_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_bin = tmp_path / "path-bin"
    path_bin.mkdir()
    path_twg = path_bin / "twg"
    path_twg.write_text("#!/bin/sh\nprintf '%s' 'TWG on PATH'\n", encoding="utf-8")
    path_twg.chmod(0o700)

    arguments = ("twg", "space", "get", _JIRA.project)
    assert asyncio.run(
        run_twg_jira(*arguments, site=_JIRA.site, environment={"PATH": str(path_bin)})
    ) == (0, b"TWG on PATH")

    monkeypatch.setenv("PATH", str(path_bin))
    assert asyncio.run(
        run_twg_jira(*arguments, site=_JIRA.site, environment={"PATH": "/usr/bin:/bin"})
    ) == (0, b'{"data":[{"key":"TEST"}]}')


@pytest.mark.usefixtures("local_twg")
def test_verify_jira_connection_uses_local_twg_with_minimal_path() -> None:
    assert asyncio.run(verify_jira_connection(_JIRA)).success


@pytest.mark.usefixtures("local_twg")
def test_auto_scan_reads_jira_using_local_twg_with_minimal_path() -> None:
    records: list[ScanJiraResult] = []
    asyncio.run(
        ScanJiraPublisher(_JIRA, None).publish(
            _run(), {}, record=records.append, check_stop=lambda: None
        )
    )
    assert len(records) == 1
    assert records[0].status == "failed"
    assert records[0].detail == "Jira returned 0 active sprints. Auto Scan needs exactly one."


@pytest.mark.usefixtures("local_twg")
def test_auto_test_reads_jira_using_local_twg_with_minimal_path() -> None:
    assert asyncio.run(AutoTestJira(_JIRA.site).issue_status("TEST-1")) == "Ready"


class _Twg:
    def __init__(self, *, existing: bool = False, outcome: str = "active") -> None:
        self.existing = existing
        self.outcome = outcome
        self.calls: list[tuple[str, ...]] = []
        self.description_path: Path | None = None
        self.created: dict[str, object] = {}
        self.records: list[ScanJiraResult] = []

    async def request(
        self,
        binary: str,
        namespace: str,
        *args: str,
        site: str,
        environment: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        assert binary == "twg" and site == _JIRA.site
        assert environment and environment["TWG_AGENT_DEFAULTS"] == "1"
        self.calls.append((namespace, *args))
        if namespace == "board" and args[0] == "query":
            assert args[1:5] == ("--project", "TEST", "--type", "scrum")
            return _reply({"boards": [{"id": 300, "type": "scrum"}], "startAt": 0, "isLast": True})
        if namespace == "board" and args[0] == "sprints":
            assert args[2:6] == ("--board-id", "300", "--state", "active")
            if self.outcome == "incomplete":
                return _reply({"sprints": [], "startAt": 0, "isLast": False})
            sprints = {
                "multiple": [{"id": 20, "state": "active"}, {"id": 21, "state": "active"}],
                "none": [],
            }.get(self.outcome, [{"id": 20, "state": "active"}])
            return _reply({"sprints": sprints, "startAt": 0, "isLast": True})
        if args[:2] == ("field", "create-metadata"):
            fields = _fields()
            if self.outcome == "labels-required":
                fields["fields"].append({"key": "labels", "required": True, "schema": {}})
            if self.outcome == "custom-priorities":
                fields["fields"].append(
                    {
                        "key": "priority",
                        "required": False,
                        "schema": {},
                        "allowedValues": [{"name": "P1"}, {"name": "P2"}],
                    }
                )
            return _reply({"fields": []} if self.outcome == "no-field" else fields)
        if args[0] == "query":
            assert "project = TEST AND issuetype = Bug" in args[2]
            assert "SCAN-APP-COUNTER" in args[2]
            if self.created:
                assert "text ~" in args[2]
                return _reply({"issues": [self.created]}, pageInfo={"hasNextPage": False})
            issues = (
                [
                    {
                        "key": "TEST-2",
                        "project": {"key": "TEST"},
                        "issuetype": {"name": "Bug"},
                        "summary": "[Lumon] Counter resets",
                        "description": "**位置：** app → file\n**Finding ID：** `SCAN-APP-COUNTER`",
                        "labels": ["lumon-finding-scan-app-counter"],
                    }
                ]
                if self.existing
                else []
            )
            return _reply({"issues": issues}, pageInfo={"hasNextPage": False})
        if args[0] == "create":
            return self.create(args)
        assert args[:3] == ("get", "TEST-10", "--fields")
        assert "labels" not in args[3].split(",")
        assert _SPRINT_FIELD in args[3]
        return _reply([self.created])

    def create(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        assert self.records[-1].status == "unknown"
        assert args[1:5] == ("--space", "TEST", "--type", "Bug")
        assert "--labels" not in args
        if self.outcome == "custom-priorities":
            assert "--priority" not in args
        else:
            assert args[args.index("--priority") + 1] == "Medium"
        assert json.loads(args[args.index("--fields-json") + 1]) == {_SPRINT_FIELD: 20}
        assert args[args.index("--description-format") + 1] == "markdown"
        self.description_path = Path(args[args.index("--description-file") + 1])
        description = self.description_path.read_text(encoding="utf-8")
        assert stat.S_IMODE(self.description_path.stat().st_mode) == 0o600
        assert "reviewed123" in description
        assert "## Problem & Impact" in description
        assert "## Steps to Reproduce" in description
        assert "**Actual Behavior:** The saved counter resets to 0" in description
        assert "## Expected Behavior & Acceptance Criteria" in description
        assert "- **AC1:** Editing an existing record preserves its saved counter." in description
        assert "## Root Cause" in description
        assert "**Key Locations:**" in description
        assert "```python\nvalue = 0\n```" in description
        assert "## Suggested Fix" in description
        assert "## Scan Metadata" in description
        assert "編輯" not in description and "Edit and save the record." in description
        assert "Finding ID" in description and "scan-run" in description
        if self.outcome == "no-response":
            return 1, b""
        self.created = {
            "key": "TEST-10",
            "project": {"key": "TEST"},
            "issuetype": {"name": "Bug"},
            "summary": args[args.index("--summary") + 1],
            "description": {"type": "doc", "content": [{"type": "text", "text": description}]},
            _SPRINT_FIELD: [{"id": 19, "state": "closed"}]
            if self.outcome == "wrong-sprint"
            else [{"id": 20, "state": "active"}],
        }
        return _reply(
            {
                "success": self.outcome != "rejected",
                "issue": {
                    "key": "TEST-10",
                    "id": "10010",
                    "self": "https://example.atlassian.net/rest/api/3/issue/10010",
                },
            }
        )

    def publish(
        self, monkeypatch: pytest.MonkeyPatch, board_id: int | None = None
    ) -> ScanJiraResult:
        monkeypatch.setattr("lumon.scan.jira.run_twg_jira", self.request)
        snapshot = PreparedWorktree(
            "app", "master", "reviewed123", "reviewed123", "/app", "", False, False, True
        )
        asyncio.run(
            ScanJiraPublisher(_JIRA, board_id).publish(
                _run(),
                {"app": snapshot},
                record=self.records.append,
                check_stop=lambda: None,
            )
        )
        return self.records[-1]


def test_auto_scan_creates_bug_in_the_discovered_sprint_and_verifies_readback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twg = _Twg()
    result = twg.publish(monkeypatch, board_id=300)
    assert result.status == "created"
    assert result.jira_url == "https://example.atlassian.net/browse/TEST-10"
    assert result.sprint_id == 20
    assert twg.created["summary"] == "[Lumon] [app] Counter resets"
    assert twg.description_path and not twg.description_path.exists()


def test_auto_scan_skips_unmatched_priority_when_jira_lists_custom_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twg = _Twg(outcome="custom-priorities")
    result = twg.publish(monkeypatch, board_id=300)
    assert result.status == "created"
    assert twg.created["summary"] == "[Lumon] [app] Counter resets"


def test_auto_scan_renders_legacy_finding_without_structured_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twg = _Twg()
    monkeypatch.setattr("lumon.scan.jira.run_twg_jira", twg.request)
    legacy = ScanFinding(
        title="[app] Legacy bug",
        severity="High",
        repository="app",
        impact="Legacy impact.",
        trigger="Run the job.",
        file="src/job.java",
        line_range="10-20",
        code_snippet="return null;",
        suggestion="Return an error.",
        root_cause="Null masks failure.",
        issue_id="SCAN-APP-COUNTER",
    )
    run = replace(ScanRun.start("scan-run", 7), findings=(legacy,))
    captured: list[str] = []

    async def capture_request(
        binary: str,
        namespace: str,
        *args: str,
        site: str,
        environment: Mapping[str, str] | None = None,
    ) -> tuple[int, bytes]:
        if args and args[0] == "create":
            assert args[args.index("--priority") + 1] == "High"
            assert args[args.index("--summary") + 1] == "[Lumon] [app] Legacy bug"
            description = Path(args[args.index("--description-file") + 1]).read_text("utf-8")
            captured.append(description)
            twg.created = {
                "key": "TEST-10",
                "project": {"key": "TEST"},
                "issuetype": {"name": "Bug"},
                "summary": args[args.index("--summary") + 1],
                "description": {"type": "doc", "content": [{"type": "text", "text": description}]},
                _SPRINT_FIELD: [{"id": 20, "state": "active"}],
            }
            return _reply({"success": True, "issue": {"key": "TEST-10"}})
        return await twg.request(binary, namespace, *args, site=site, environment=environment)

    monkeypatch.setattr("lumon.scan.jira.run_twg_jira", capture_request)
    asyncio.run(
        ScanJiraPublisher(_JIRA, 300).publish(
            run, {}, record=twg.records.append, check_stop=lambda: None
        )
    )
    assert twg.records[-1].status == "created"
    assert captured
    assert "## Expected Behavior & Acceptance Criteria" not in captured[0]
    assert "- `app`: `src/job.java` (`10-20`)" in captured[0]
    assert "```java\nreturn null;\n```" in captured[0]


def test_auto_scan_reuses_a_bug_created_without_labels(monkeypatch: pytest.MonkeyPatch) -> None:
    twg = _Twg()
    assert twg.publish(monkeypatch).status == "created"
    result = twg.publish(monkeypatch)
    assert result.status == "existing" and result.jira_key == "TEST-10"
    assert sum(call[:2] == ("workitem", "create") for call in twg.calls) == 1


def test_auto_scan_reuses_a_legacy_bug_with_the_same_finding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    twg = _Twg(existing=True)
    result = twg.publish(monkeypatch)
    assert result.status == "existing" and result.jira_key == "TEST-2"
    assert not any(call[:2] == ("workitem", "create") for call in twg.calls)


def test_auto_scan_does_not_publish_ambiguous_finding_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    twg = _Twg()
    monkeypatch.setattr("lumon.scan.jira.run_twg_jira", twg.request)
    run = _run()
    finding = run.findings[0]
    ambiguous = replace(run, findings=(finding, replace(finding, title="Another issue")))

    asyncio.run(
        ScanJiraPublisher(_JIRA, None).publish(
            ambiguous,
            {},
            record=twg.records.append,
            check_stop=lambda: None,
        )
    )

    assert not twg.calls
    assert len(twg.records) == 2
    assert all(result.status == "failed" for result in twg.records)


@pytest.mark.parametrize(
    ("outcome", "detail"),
    [
        ("none", "0 active sprints"),
        ("multiple", "2 active sprints"),
        ("incomplete", "incomplete board or sprint list"),
        ("no-field", "does not offer a Sprint field"),
        ("labels-required", "requires an additional field"),
    ],
)
def test_auto_scan_does_not_create_a_backlog_bug_without_an_active_sprint(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    detail: str,
) -> None:
    twg = _Twg(outcome=outcome)
    result = twg.publish(monkeypatch)
    assert result.status == "failed" and detail in result.detail
    assert not any(call[:2] == ("workitem", "create") for call in twg.calls)


@pytest.mark.parametrize(
    ("outcome", "status"),
    [("wrong-sprint", "failed"), ("no-response", "unknown"), ("rejected", "unknown")],
)
def test_auto_scan_preserves_partial_jira_results_without_retrying_creation(
    monkeypatch: pytest.MonkeyPatch,
    outcome: str,
    status: str,
) -> None:
    twg = _Twg(outcome=outcome)
    result = twg.publish(monkeypatch)
    assert result.status == status
    assert result.jira_key == ("TEST-10" if outcome == "wrong-sprint" else None)
    assert sum(call[:2] == ("workitem", "create") for call in twg.calls) == 1


def test_legacy_jira_draft_round_trips_without_overriding_english_fields() -> None:
    run = _run()
    assert ScanRun.from_payload(run.as_payload()) == run


@pytest.mark.parametrize("indexed", [True, False])
def test_retry_does_not_create_again_when_jira_already_returned_a_key(
    monkeypatch: pytest.MonkeyPatch, indexed: bool
) -> None:
    twg = _Twg(outcome="wrong-sprint")
    failed = twg.publish(monkeypatch)
    assert failed.status == "failed" and failed.jira_key == "TEST-10"
    if not indexed:
        twg.created.clear()
    asyncio.run(
        ScanJiraPublisher(_JIRA, None).publish(
            replace(_run(), jira_results=(failed,)),
            {},
            record=twg.records.append,
            check_stop=lambda: None,
        )
    )
    assert twg.records[-1].status == ("existing" if indexed else "unknown")
    assert twg.records[-1].jira_key == "TEST-10"
    assert sum(call[:2] == ("workitem", "create") for call in twg.calls) == 1
