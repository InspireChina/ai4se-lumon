"""Verify Auto Scan publication against a fake TWG transport."""

from __future__ import annotations

import asyncio
import json
import stat
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

import pytest

from lumon.scan.jira import ScanJiraPublisher
from lumon.scan.model import JiraBugDraft, ScanFinding, ScanJiraResult, ScanRun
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
        trigger="Edit a saved record.",
        file="src/counter.py",
        line_range="10-12",
        code_snippet="value = 0",
        suggestion="Use the saved count.",
        root_cause="The edit path reinitializes the count.",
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


def _fields() -> dict[str, object]:
    return {
        "fields": [
            {"fieldId": "summary", "required": True, "schema": {}, "operations": ["set"]},
            {"key": _SPRINT_FIELD, "schema": {"custom": _SPRINT_SCHEMA}, "operations": ["set"]},
        ],
    }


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
            return _reply({"fields": []} if self.outcome == "no-field" else _fields())
        if args[0] == "query":
            assert "project = TEST AND issuetype = Bug" in args[2]
            assert "SCAN-APP-COUNTER" in args[2]
            issues = (
                [
                    {
                        "key": "TEST-2",
                        "project": {"key": "TEST"},
                        "issuetype": {"name": "Bug"},
                        "summary": "[Lumon] Counter resets",
                        "description": "Location: app\n**Finding ID:** `SCAN-APP-COUNTER`",
                        "labels": ["lumon-auto-scan"],
                    }
                ]
                if self.existing
                else []
            )
            return _reply({"issues": issues}, pageInfo={"hasNextPage": False})
        if args[0] == "create":
            return self.create(args)
        assert args[:3] == ("get", "TEST-10", "--fields")
        assert _SPRINT_FIELD in args[3]
        return _reply([self.created])

    def create(self, args: tuple[str, ...]) -> tuple[int, bytes]:
        assert self.records[-1].status == "unknown"
        assert args[1:5] == ("--space", "TEST", "--type", "Bug")
        assert json.loads(args[args.index("--fields-json") + 1]) == {_SPRINT_FIELD: 20}
        assert args[args.index("--description-format") + 1] == "markdown"
        self.description_path = Path(args[args.index("--description-file") + 1])
        description = self.description_path.read_text(encoding="utf-8")
        assert stat.S_IMODE(self.description_path.stat().st_mode) == 0o600
        assert "reviewed123" in description
        assert description.count("## ") == 3
        assert "Finding ID" in description and "scan-run" in description
        if self.outcome == "no-response":
            return 1, b""
        self.created = {
            "key": "TEST-10",
            "project": {"key": "TEST"},
            "issuetype": {"name": "Bug"},
            "summary": args[args.index("--summary") + 1],
            "description": {"type": "doc", "content": [{"type": "text", "text": description}]},
            "labels": args[args.index("--labels") + 1].split(","),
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
    assert twg.created["summary"] == "[Lumon] 編輯記錄時計數歸零"
    assert twg.description_path and not twg.description_path.exists()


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
