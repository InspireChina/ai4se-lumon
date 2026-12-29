"""Evidence and acceptance checks at the public worker boundary."""

import asyncio
import base64
import json
import os
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError

from lumon.auto_test.control import Progress, RunControl, Submit, send
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.evidence import Attachment
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.jira_report import comment_body, previews
from lumon.auto_test.jira_report import report as jira_report
from lumon.auto_test.model import JiraInquiry, JiraReply
from lumon.auto_test.model import TestRun as Receipt
from lumon.auto_test.store import RunStore
from lumon.errors import PreflightError

_SECRET = uuid4().hex
_ENCODED = base64.b64encode(_SECRET.encode()).decode()


def _screenshot(path: Path, color: str = "blue") -> None:
    image = Image.new("RGB", (32, 20), "white")
    image.paste(color, (4, 4, 24, 12))
    image.save(path)


@pytest.fixture
def worker(tmp_path: Path) -> RunControl:
    store = RunStore(tmp_path)
    receipt = Receipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site="qa.atlassian.net",
        issue_key="QA-1",
        issue_title="Save draft",
        phase="testing",
    )
    store.save(receipt)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (store.directory(receipt.run_id) / "evidence").mkdir()
    _screenshot(inbox / "proof.png")
    return RunControl(
        store,
        receipt,
        JiraIssue("QA-1", "Save draft", "Draft is visible."),
        frozenset({"web"}),
        inbox,
        Redactor(passwords=(_SECRET,)),
    )


def _submit(*, quote: str = "Draft is visible.", **changes: object) -> Submit:
    case: dict[str, object] = dict(
        title="Save draft",
        case_id="TC-001",
        preconditions="Signed in to DEV with a QA account.",
        mode="real",
        status="passed",
        expected="Draft shown",
        actual="Shown",
        ac_refs=["AC-1"],
        path="Happy",
        primary_platform="web",
        steps=[{"platform": "web", "action": "Save"}],
    )
    report = {
        "cases": [{**case, **changes}],
        "criteria": [dict(id="AC-1", quote=quote)],
        "summary": {"language": "en", "finding": "Saved"},
    }
    return Submit.model_validate({"report": report})


_FILE = Attachment(file="proof.png", case_id="TC-001", ac=("AC-1",), platform="web", mode="real")


@pytest.mark.parametrize(
    "invalid",
    [
        _submit(mode="mock"),
        _submit(mode="mock", status="review"),
        _submit(quote="Invented AC"),
        _submit(ac_refs=["AC-9"]),
        _submit(primary_platform="ios"),
        _submit(case_id="TC-002"),
        _submit(artifacts=[]),
        _submit(actual=" "),
        _submit(steps=[{"platform": "ios", "action": "Save"}]),
        _submit(status="wrong", debug=_SECRET),
    ],
)
def test_rejected_report_can_be_corrected(worker: RunControl, invalid: Submit) -> None:
    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            with pytest.raises(PreflightError, match="evidence"):
                await asyncio.to_thread(send, uid, _submit())
            await asyncio.to_thread(send, uid, _FILE)
            with pytest.raises(PreflightError) as error:
                await asyncio.to_thread(send, uid, invalid)
            assert _SECRET not in str(error.value)
            assert not worker.store.load(uid).report
            await asyncio.to_thread(send, uid, _submit())
            with pytest.raises(PreflightError):
                await asyncio.to_thread(send, uid, _submit())
        with pytest.raises(PreflightError):
            await asyncio.to_thread(send, uid, Progress(detail="Late"))
        assert worker.store.load(uid).model_copy(update={"status": "completed"}).acceptance_passed

    asyncio.run(check())


@pytest.mark.parametrize("with_preview", [True, False])
def test_manual_case_is_reported_without_an_automatic_verdict_or_question(
    worker: RunControl, with_preview: bool
) -> None:
    worker.issue = JiraIssue("QA-1", "Email", "Draft is visible. Check receipt.")
    payload = _submit().report
    assert isinstance(payload, dict)
    criteria = payload["criteria"]
    assert isinstance(criteria, list)
    if not with_preview:
        payload["cases"] = []
        criteria.clear()
    criteria.append({"id": "AC-2", "quote": "Check receipt."})
    payload["manual_checks"] = [
        {
            "case_id": "MT-001",
            "title": "Verify delivery",
            "ac_refs": ["AC-1", "AC-2"] if with_preview else ["AC-2"],
            "primary_platform": "web",
            "target": "Portal",
            "environment": "Staging",
            "reason": "No isolated inbox for automation",
            "preconditions": ["Use an isolated test mailbox"],
            "test_data": ["A draft with a unique subject"],
            "steps": [
                {"action": "Send to the test address", "expected": "Send accepted"},
                {
                    "action": "Check the inbox",
                    "expected": "Subject matches",
                    "platform": "ios",
                    "target": "Mail",
                },
            ],
        }
    ]

    async def check() -> None:
        async with worker.listen():
            if with_preview:
                await asyncio.to_thread(send, worker.run.run_id, _FILE)
            await asyncio.to_thread(send, worker.run.run_id, Submit(report=payload))

    asyncio.run(check())
    run = worker.store.load(worker.run.run_id).model_copy(update={"status": "completed"})
    assert run.needs_block_transition
    assert not run.acceptance_passed
    assert not run.waiting_for_reply
    body = comment_body(run, "marker")
    for fragment in (
        "MT-001",
        "AC-2",
        "Staging",
        "Portal",
        "No isolated inbox",
        "isolated test mailbox",
        "unique subject",
        "iOS",
        "Mail",
        "Check the inbox → Subject matches",
    ):
        assert fragment in body
    assert "Evidence to attach" not in body and "After testing" not in body
    assert run.report and len(run.report.automatic_criteria) == int(with_preview)


def test_incomplete_or_untraceable_manual_cases_can_be_corrected(worker: RunControl) -> None:
    manual: dict[str, object] = {
        "case_id": "MT-001",
        "title": "Offline recovery",
        "ac_refs": ["AC-1"],
        "primary_platform": "web",
        "target": "Portal",
        "environment": "DEV",
        "reason": "Physical device required",
        "preconditions": ["Sign in as QA"],
        "test_data": ["New draft"],
        "steps": [{"action": "Reconnect and retry", "expected": "Draft is visible"}],
    }

    def request(entries: list[dict[str, object]]) -> Submit:
        return Submit.model_validate(
            {
                "report": {
                    "criteria": [{"id": "AC-1", "quote": "Draft is visible."}],
                    "cases": [],
                    "manual_checks": entries,
                    "summary": {"language": "en", "finding": "Device check pending"},
                }
            }
        )

    async def check() -> None:
        async with worker.listen():
            invalid_fields: tuple[dict[str, object], ...] = (
                {"case_id": "MT-003"},
                {"ac_refs": ["AC-9"]},
                {"status": "passed"},
                {"test_data": ["—"]},
                {"preconditions": []},
                {"steps": [{"action": "Save"}]},
            )
            for invalid in invalid_fields:
                with pytest.raises(PreflightError):
                    await asyncio.to_thread(
                        send, worker.run.run_id, request([{**manual, **invalid}])
                    )
            too_long = [
                {**manual, "case_id": f"MT-{i:03d}", "test_data": ["x" * 600] * 8}
                for i in range(1, 9)
            ]
            with pytest.raises(PreflightError, match="Shorten"):
                await asyncio.to_thread(send, worker.run.run_id, request(too_long))
            assert worker.store.load(worker.run.run_id).report is None
            await asyncio.to_thread(send, worker.run.run_id, request([manual]))

    asyncio.run(check())
    assert worker.run.report and worker.run.report.manual_only


def test_pure_backend_case_passes_with_structured_json_evidence_and_no_ui_platform(
    tmp_path: Path,
) -> None:
    store = RunStore(tmp_path)
    receipt = Receipt(
        run_id=uuid4(),
        workspace_id=uuid4(),
        jira_site="qa.atlassian.net",
        issue_key="BUG-42",
        issue_title="Order sync job",
        phase="testing",
    )
    store.save(receipt)
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (store.directory(receipt.run_id) / "evidence").mkdir()
    valid_json = {
        "environment": "DEV",
        "service": "order-service",
        "version": "2.14.0",
        "source": "api",
        "action": "Invoke POST /api/v1/orders/sync with Admin Portal DEV session",
        "observed": "HTTP 200 returned synced=12 and order_sync_logs recorded COMPLETED.",
        "cleanup": "Deleted batch_qa_42 and verified 0 remaining rows.",
    }
    (inbox / "api-sync.json").write_text(json.dumps(valid_json), encoding="utf-8")
    (inbox / "bad.json").write_text('{"environment": "DEV"}', encoding="utf-8")
    (inbox / "secret.json").write_text(
        json.dumps({**valid_json, "observed": f"leaked {_SECRET}"}), encoding="utf-8"
    )
    Image.new("RGB", (32, 20)).save(inbox / "wrong.png")
    control = RunControl(
        store,
        receipt,
        JiraIssue("BUG-42", "Order sync job", "POST /api/v1/orders/sync writes COMPLETED log."),
        frozenset(),
        inbox,
        Redactor(passwords=(_SECRET,)),
    )
    case_payload = {
        "case_id": "TC-001",
        "ac_refs": ["AC-1"],
        "title": "Trigger order sync API in DEV and verify COMPLETED log",
        "path": "Happy",
        "primary_platform": "backend",
        "preconditions": "Valid DEV admin session from Admin Portal; order-service healthy.",
        "test_data": "Created batch_qa_42 with 12 test orders; cleaned up after verification.",
        "steps": [
            {
                "platform": "backend",
                "target": "order-service",
                "action": "Call POST /api/v1/orders/sync and query order_sync_logs",
            }
        ],
        "expected": "API returns HTTP 200 with synced=12 and writes COMPLETED log.",
        "actual": "API returned HTTP 200 (synced=12) and DB showed COMPLETED log.",
        "mode": "real",
        "status": "passed",
    }
    report_payload = {
        "criteria": [{"id": "AC-1", "quote": "POST /api/v1/orders/sync writes COMPLETED log."}],
        "cases": [case_payload],
        "summary": {"language": "en", "finding": "Backend order sync verified in DEV."},
    }

    async def check() -> None:
        uid = control.run.run_id
        async with control.listen():
            with pytest.raises(PreflightError, match="Backend evidence must be a .json file"):
                await asyncio.to_thread(
                    send,
                    uid,
                    Attachment(
                        file="wrong.png",
                        case_id="TC-001",
                        ac=("AC-1",),
                        platform="backend",
                        target="order-service",
                        step=1,
                        mode="real",
                    ),
                )
            with pytest.raises(PreflightError, match="Invalid backend acceptance JSON"):
                await asyncio.to_thread(
                    send,
                    uid,
                    Attachment(
                        file="bad.json",
                        case_id="TC-001",
                        ac=("AC-1",),
                        platform="backend",
                        target="order-service",
                        step=1,
                        mode="real",
                    ),
                )
            with pytest.raises(PreflightError, match="credentials"):
                await asyncio.to_thread(
                    send,
                    uid,
                    Attachment(
                        file="secret.json",
                        case_id="TC-001",
                        ac=("AC-1",),
                        platform="backend",
                        target="order-service",
                        step=1,
                        mode="real",
                    ),
                )
            await asyncio.to_thread(
                send,
                uid,
                Attachment(
                    file="api-sync.json",
                    case_id="TC-001",
                    ac=("AC-1",),
                    platform="backend",
                    target="order-service",
                    step=1,
                    mode="real",
                ),
            )
            with pytest.raises(PreflightError, match="Mock cannot pass"):
                await asyncio.to_thread(
                    send,
                    uid,
                    Submit.model_validate(
                        {
                            "report": {
                                **report_payload,
                                "cases": [{**case_payload, "mode": "mock"}],
                            }
                        }
                    ),
                )
            await asyncio.to_thread(send, uid, Submit.model_validate({"report": report_payload}))

    asyncio.run(check())
    saved = store.load(receipt.run_id).model_copy(update={"status": "completed"})
    assert saved.acceptance_passed and not saved.needs_block_transition
    assert saved.results[0].artifacts[0].kind == "record"
    assert saved.results[0].artifacts[0].summary and "API · DEV · order-service" in (
        saved.results[0].artifacts[0].summary
    )
    body = comment_body(saved, "marker")
    assert "Backend · order-service" in body and "HTTP 200 returned synced=12" in body


def test_mixed_ui_and_backend_case_requires_both_evidences(worker: RunControl) -> None:
    (worker.inbox / "db-check.json").write_text(
        json.dumps(
            {
                "environment": "DEV",
                "service": "draft-db",
                "source": "database",
                "action": "Query drafts table for saved row",
                "observed": "Row draft_1 exists with status=DRAFT.",
            }
        ),
        encoding="utf-8",
    )
    payload = {
        "criteria": [{"id": "AC-1", "quote": "Draft is visible."}],
        "cases": [
            {
                "case_id": "TC-001",
                "ac_refs": ["AC-1"],
                "title": "Save draft in Web UI and confirm persisted row in database",
                "path": "Happy",
                "primary_platform": "web",
                "preconditions": "Signed in to DEV Web portal with editor role.",
                "steps": [
                    {"platform": "web", "action": "Click Save on the draft editor"},
                    {
                        "platform": "backend",
                        "target": "draft-db",
                        "action": "Verify persisted row in drafts table",
                    },
                ],
                "expected": "UI confirms save and database persists status=DRAFT.",
                "actual": "UI showed Saved and database confirmed row draft_1 with status=DRAFT.",
                "mode": "real",
                "status": "passed",
            }
        ],
        "summary": {"language": "en", "finding": "Web save and DB persistence verified."},
    }

    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE.model_copy(update={"step": 1}))
            with pytest.raises(PreflightError, match="evidence"):
                await asyncio.to_thread(send, uid, Submit.model_validate({"report": payload}))
            await asyncio.to_thread(
                send,
                uid,
                Attachment(
                    file="db-check.json",
                    case_id="TC-001",
                    ac=("AC-1",),
                    platform="backend",
                    target="draft-db",
                    step=2,
                    mode="real",
                ),
            )
            await asyncio.to_thread(send, uid, Submit.model_validate({"report": payload}))

    asyncio.run(check())
    saved = worker.store.load(worker.run.run_id).model_copy(update={"status": "completed"})
    assert saved.acceptance_passed
    assert [a.kind for a in saved.results[0].artifacts] == ["screenshot", "record"]


def test_reported_case_rejects_placeholder_preconditions_while_legacy_case_reads(
    worker: RunControl,
) -> None:
    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE)
            for placeholder in ("—", "-", "--"):
                with pytest.raises(PreflightError, match="Invalid report at cases.0"):
                    await asyncio.to_thread(send, uid, _submit(preconditions=placeholder))

    asyncio.run(check())
    legacy = Receipt.model_validate(
        {
            "run_id": str(uuid4()),
            "workspace_id": str(uuid4()),
            "jira_site": "qa.atlassian.net",
            "issue_key": "QA-9",
            "issue_title": "Legacy",
            "report": {
                "criteria": [{"id": "AC-1", "quote": "Draft"}],
                "cases": [
                    {
                        "title": "Old",
                        "ac_refs": ["AC-1"],
                        "primary_platform": "web",
                        "path": "Happy",
                        "preconditions": "—",
                        "steps": [{"platform": "web", "action": "Save"}],
                        "expected": "Saved",
                    }
                ],
                "gaps": [],
            },
        }
    )
    assert legacy.report and legacy.report.cases[0].preconditions == "—"


def test_clarification_can_supply_an_ac_but_cannot_replace_evidence(worker: RunControl) -> None:
    thread = JiraInquiry(
        questions=("Who can edit?",),
        replies=(JiraReply(comment_id="201", body="Editors can edit drafts."),),
    )
    worker.issue = JiraIssue("QA-1", "Save draft", "Draft is visible.", clarifications=(thread,))

    async def check() -> None:
        uid = worker.run.run_id
        submission = _submit(quote="Editors can edit drafts.")
        async with worker.listen():
            with pytest.raises(PreflightError, match="evidence"):
                await asyncio.to_thread(send, uid, submission)
            await asyncio.to_thread(send, uid, _FILE)
            with pytest.raises(PreflightError, match="Quote each AC"):
                await asyncio.to_thread(send, uid, _submit(quote="Who can edit?"))
            await asyncio.to_thread(send, uid, submission)
        assert worker.store.load(uid).results[0].status == "passed"

    asyncio.run(check())


def test_mock_media_cannot_establish_real_acceptance(worker: RunControl) -> None:
    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE.model_copy(update={"mode": "mock"}))
            for submission in (_submit(), _submit(mode="mock")):
                with pytest.raises(PreflightError):
                    await asyncio.to_thread(send, uid, submission)
            await asyncio.to_thread(send, uid, _submit(status="review", mode="mock"))
        run = worker.store.load(uid).model_copy(update={"status": "completed"})
        assert run.results[0].simulated and run.artifacts[0].simulated
        assert run.needs_block_transition and not run.acceptance_passed

    asyncio.run(check())


@pytest.mark.parametrize(
    "bad",
    [
        "symlink",
        "hardlink",
        "fifo",
        "empty",
        "fake",
        "oversized",
        "fake-video",
        "credential",
        "encoded",
    ],
)
def test_refuses_untrusted_media(worker: RunControl, bad: str) -> None:
    path = worker.inbox / ("fake.mp4" if bad == "fake-video" else "bad.png")
    source = worker.inbox / "proof.png"
    if bad == "symlink":
        path.symlink_to(source)
    elif bad == "hardlink":
        path.hardlink_to(source)
    elif bad == "fifo":
        os.mkfifo(path)
    elif bad == "oversized":
        with path.open("wb") as stream:
            stream.truncate(17 * 1024 * 1024)
    elif bad in {"credential", "encoded"}:
        path.write_bytes(
            source.read_bytes() + (_SECRET if bad == "credential" else _ENCODED).encode()
        )
    else:
        path.write_bytes(b"" if bad == "empty" else b"fake")
    with pytest.raises(ValidationError):
        Attachment.model_validate({**_FILE.model_dump(), "file": "../proof.png"})

    async def check() -> None:
        async with worker.listen():
            with pytest.raises(PreflightError) as error:
                await asyncio.to_thread(
                    send, worker.run.run_id, _FILE.model_copy(update={"file": path.name})
                )
            assert _SECRET not in str(error.value) and _ENCODED not in str(error.value)

    asyncio.run(check())
    assert worker.store.load(worker.run.run_id).artifacts == ()
    assert not list((worker.store.directory(worker.run.run_id) / "evidence").iterdir())


def test_legacy_json_drops_execution_inputs_and_keeps_outcomes(worker: RunControl) -> None:
    run = worker.run
    fields = run.model_dump(mode="json", exclude={"report", "pending_evidence"})
    fields["plan"] = {
        "criteria": [{"id": "AC-1", "quote": "Draft"}],
        "cases": [
            {
                "title": "Save draft",
                "primary_platform": "web",
                "path": "Happy",
                "ac_refs": ["AC-1"],
                "steps": [{"platform": "web", "action": "Save"}],
                "expected": "Draft",
                "preparation": {"options": [{"kind": "portal"}]},
                "backend_repositories": ["api"],
                "checks": [],
                "read_only": True,
                "web_login_account": "QA-1-1-1",
            }
        ],
        "questions": [{"criterion": "Draft", "question": "Which?"}],
        "answers": [],
        "gaps": [],
    }
    fields["results"] = [{"case_id": "TC-001", "status": "blocked", "detail": "Missing draft"}]
    path = worker.store.directory(run.run_id) / "run.json"
    path.write_text(json.dumps(fields))
    restored = worker.store.load(run.run_id)
    assert restored.report and restored.report.cases[0].title == "Save draft"
    assert restored.results[0].status == "blocked" and restored.awaiting_legacy_clarification
    assert "preparation" not in restored.model_dump_json() and "preparation" in path.read_text()


@pytest.mark.parametrize("mobile", ["ios", "android"])
def test_cross_platform_case_needs_evidence_from_both_ends(worker: RunControl, mobile: str) -> None:
    worker.platforms = frozenset({"web", "ios", "android"})
    uid = worker.run.run_id
    report = _submit(
        primary_platform=mobile,
        steps=[
            {"platform": "web", "action": "Save draft"},
            {"platform": mobile, "action": "Open the same draft"},
        ],
    )

    async def check() -> None:
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE)
            with pytest.raises(PreflightError, match="evidence"):
                await asyncio.to_thread(send, uid, report)
            _screenshot(worker.inbox / "mobile.png", "green")
            proof = _FILE.model_copy(update={"platform": mobile, "file": "mobile.png"})
            await asyncio.to_thread(send, uid, proof)
            await asyncio.to_thread(send, uid, report)

    asyncio.run(check())
    saved = worker.store.load(uid)
    assert saved.report and saved.report.cases[0].platforms == ("web", mobile)
    assert {file.platform for file in saved.results[0].artifacts} == {"web", mobile}


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
def test_video_attachment_decodes_a_frame(worker: RunControl) -> None:
    clip = worker.inbox / "demo.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=32x32:duration=1",
            "-c:v",
            "mpeg4",
            str(clip),
        ],
        check=True,
    )

    async def check() -> None:
        async with worker.listen():
            await asyncio.to_thread(
                send, worker.run.run_id, _FILE.model_copy(update={"file": clip.name})
            )

    asyncio.run(check())
    assert worker.run.artifacts[0].kind == "video"


def test_attachment_retry_and_evidence_integrity(worker: RunControl) -> None:
    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            for _ in range(2):
                await asyncio.to_thread(send, uid, _FILE)
            assert len(worker.run.pending_evidence) == 1
            for changes in (
                {"platform": "android"},
                {"mode": "mock"},
                {"mode": "mock", "case_id": "TC-002"},
                {"case_id": "TC-002"},
                {"attempt": 2},
                {"step": 2},
                {"purpose": "diagnostic"},
                {"ac": ("AC-2",)},
            ):
                with pytest.raises(PreflightError):
                    await asyncio.to_thread(send, uid, _FILE.model_copy(update=changes))
            await asyncio.to_thread(send, uid, _submit())
        _, path = worker.store.artifact(uid, worker.run.artifacts[0].filename)
        path.write_bytes(bytes(path.stat().st_size))
        with pytest.raises(PreflightError, match="changed"):
            worker.store.verify_evidence(worker.run)

    asyncio.run(check())


def test_accepts_unhyphenated_ac_ids_end_to_end(worker: RunControl) -> None:
    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE.model_copy(update={"ac": ("AC1",)}))
            payload = _submit()
            report = dict(payload.report) if isinstance(payload.report, dict) else {}
            report["criteria"] = [{"id": "AC1", "quote": "Draft is visible."}]
            cases = report["cases"]
            assert isinstance(cases, list) and isinstance(cases[0], dict)
            report["cases"] = [{**cases[0], "ac_refs": ["AC1"]}]
            await asyncio.to_thread(send, uid, Submit(report=report))
        assert worker.run.report is not None
        assert worker.run.report.criteria[0].id == "AC1"
        assert worker.run.artifacts[0].ac_refs == ("AC1",)

    asyncio.run(check())


def test_prune_expired_evidence_protects_recent_active_and_pending_runs(tmp_path: Path) -> None:
    from datetime import UTC, datetime, timedelta

    from lumon.auto_test.model import JiraInquiry, JiraReceipt, TestRun
    from lumon.auto_test.store import RunStore

    store = RunStore(tmp_path)
    now = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    old = now - timedelta(days=20)
    recent = now - timedelta(days=2)

    def seed(run: TestRun) -> Path:
        store.save(run)
        run_dir = store.directory(run.run_id)
        (run_dir / "evidence").mkdir()
        (run_dir / "evidence" / "proof.png").write_bytes(b"png")
        (run_dir / "run.log").write_text("log\n", encoding="utf-8")
        return run_dir

    workspace_id = uuid4()
    expired_run = TestRun(
        run_id=uuid4(),
        workspace_id=workspace_id,
        jira_site="example.atlassian.net",
        issue_key="PROJ-1",
        issue_title="Old published run",
        started_at=old,
        finished_at=old,
        status="completed",
        has_log=True,
        jira=JiraReceipt(status="published", done_confirmed=True),
    )
    pending_publish_run = expired_run.model_copy(
        update={
            "run_id": uuid4(),
            "issue_key": "PROJ-2",
            "jira": JiraReceipt(status="failed"),
        }
    )
    waiting_reply_run = expired_run.model_copy(
        update={
            "run_id": uuid4(),
            "issue_key": "PROJ-3",
            "inquiry": JiraInquiry(questions=("Need role?",)),
            "jira": JiraReceipt(
                status="published",
                qa_claim_status="confirmed",
                block_confirmed=True,
                comment_id="100",
                comment_revision="rev1",
            ),
        }
    )
    running_run = expired_run.model_copy(
        update={"run_id": uuid4(), "issue_key": "PROJ-4", "status": "running", "finished_at": None}
    )
    recent_run = expired_run.model_copy(
        update={
            "run_id": uuid4(),
            "issue_key": "PROJ-5",
            "started_at": recent,
            "finished_at": recent,
        }
    )

    expired_dir = seed(expired_run)
    pending_dir = seed(pending_publish_run)
    waiting_dir = seed(waiting_reply_run)
    running_dir = seed(running_run)
    recent_dir = seed(recent_run)

    # Seed one old (>14d) archive and one recent (<14d) archive.
    old_archive = tmp_path / "lumon" / "runs" / "test-archive" / "PROJ-1" / "20261201-100000-abc"
    old_archive.mkdir(parents=True)
    (old_archive / "file.bin").write_bytes(b"old")
    new_archive = tmp_path / "lumon" / "runs" / "test-archive" / "PROJ-5" / "20261224-100000-def"
    new_archive.mkdir(parents=True)
    (new_archive / "file.bin").write_bytes(b"new")

    expired_count, removed_archives = store.prune_expired_evidence(
        retention_days=14, min_keep_runs=1, now=now
    )
    assert expired_count == 1
    assert removed_archives == 1
    assert not (expired_dir / "evidence").exists()
    assert not (expired_dir / "run.log").exists()
    assert (expired_dir / "evidence.expired").is_file()
    assert store.load(expired_run.run_id).evidence_expired is True
    for protected in (pending_dir, waiting_dir, running_dir, recent_dir):
        assert (protected / "evidence" / "proof.png").is_file()
    assert not old_archive.exists()
    assert not old_archive.parent.exists()
    assert (new_archive / "file.bin").is_file()


def test_jira_evidence_truncation_preserves_header_and_newest_comments() -> None:
    from lumon.auto_test.jira import assemble_evidence

    old_comment = "OLD_DECISION " + ("x" * 20_000)
    middle_comment = "MIDDLE_NOISE " + ("y" * 20_000)
    latest_comment = "LATEST_CLARIFICATION: use admin role in DEV."
    evidence = assemble_evidence(
        "Card title",
        "Core requirement description.",
        [old_comment, middle_comment, latest_comment],
        limit=32_000,
    )
    assert len(evidence) <= 32_000
    assert "Card title" in evidence
    assert "Core requirement description." in evidence
    assert "LATEST_CLARIFICATION: use admin role in DEV." in evidence
    assert "[... earlier comments omitted ...]" in evidence
    assert "OLD_DECISION" not in evidence


def test_ac_quote_normalization_ignores_markdown_decorations(worker: RunControl) -> None:
    from dataclasses import replace

    worker.issue = replace(
        worker.issue,
        evidence=(
            "Title\n\n"
            "| **AC1** | Calling **`POST /api/orders`** saves **COMPLETED** status |\n"
            "点击**提交**按钮后，状态变为 `COMPLETED`（`draft`），**AC2**: 100 items。\n"
            "将__旧值__替换为~~临时~~新值"
        ),
    )

    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE.model_copy(update={"ac": ("AC1", "AC2")}))
            payload = _submit()
            report = dict(payload.report) if isinstance(payload.report, dict) else {}
            report["criteria"] = [
                {"id": "AC1", "quote": "Calling POST /api/orders saves COMPLETED status"},
                {
                    "id": "AC2",
                    "quote": (
                        "点击提交按钮后，状态变为 COMPLETED（draft），AC2: 100 items。 "
                        "将旧值替换为临时新值"
                    ),
                },
            ]
            cases = report["cases"]
            assert isinstance(cases, list) and isinstance(cases[0], dict)
            report["cases"] = [{**cases[0], "ac_refs": ["AC1", "AC2"]}]
            await asyncio.to_thread(send, uid, Submit(report=report))
        assert worker.run.report is not None
        assert [item.id for item in worker.run.report.criteria] == ["AC1", "AC2"]

    asyncio.run(check())


@pytest.mark.parametrize(
    ("source", "misquote"),
    [
        ("Limit the payload to `2**10` bytes.", "Limit the payload to 210 bytes."),
        ("Use the order__id field.", "Use the orderid field."),
        ("Use `order__item__id` here.", "Use orderitemid here."),
        ("Calculate 2**3 + 2**4.", "Calculate 23 + 24."),
    ],
)
def test_ac_quote_preserves_literal_symbols(worker: RunControl, source: str, misquote: str) -> None:
    worker.issue = JiraIssue("QA-1", "Save draft", source)

    async def check() -> None:
        uid = worker.run.run_id
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE)
            with pytest.raises(PreflightError, match="Quote each AC"):
                await asyncio.to_thread(send, uid, _submit(quote=misquote))
            await asyncio.to_thread(send, uid, _submit(quote=source.replace("`", "")))
        assert worker.run.report is not None

    asyncio.run(check())


def test_qa_variables_are_private_to_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.agents.agent.runner import CodexAgentRunner, create_agent_runner
    from lumon.auto_test.config import AutoTestSettings
    from lumon.auto_test.preflight import inspect_preflight

    monkeypatch.setenv("LUMON_QA_PASSWORD", _SECRET)
    runner = create_agent_runner(
        codex_home=tmp_path, ephemeral=True, exclude_environment_prefixes=("LUMON_QA_",)
    )
    assert isinstance(runner, CodexAgentRunner)
    assert runner.tool.environment and "LUMON_QA_PASSWORD" not in runner.tool.environment
    monkeypatch.setattr(
        "lumon.auto_test.preflight.verify_jira_connection",
        AsyncMock(return_value=Mock(success=False, detail=f"{_SECRET} {_ENCODED}")),
    )
    settings = AutoTestSettings(jira_site="qa.atlassian.net", jira_project="QA")
    report = asyncio.run(
        inspect_preflight(settings, codex=Mock(), repositories=frozenset(), environment=os.environ)
    )
    assert _SECRET not in report.model_dump_json() and _ENCODED not in report.model_dump_json()


@pytest.mark.parametrize("color", ["white", "black", "transparent"])
def test_blank_screenshot_is_rejected_before_it_can_count(worker: RunControl, color: str) -> None:
    fill = (255, 255, 255, 0) if color == "transparent" else color
    Image.new("RGBA", (32, 32), fill).save(worker.inbox / "proof.png")

    async def check() -> None:
        async with worker.listen():
            with pytest.raises(PreflightError, match="Blank screenshot"):
                await asyncio.to_thread(send, worker.run.run_id, _FILE)
            _screenshot(worker.inbox / "proof.png")
            await asyncio.to_thread(send, worker.run.run_id, _FILE)
            await asyncio.to_thread(send, worker.run.run_id, _submit())

    asyncio.run(check())
    assert len(worker.run.artifacts) == 1


def test_evidence_must_match_the_configured_target_and_step(worker: RunControl) -> None:
    worker.targets = frozenset({("web", "Portal"), ("web", "Admin")})
    uid = worker.run.run_id
    steps = [
        dict(platform="web", target="Portal", action="Save"),
        dict(platform="web", target="Admin", action="Check saved draft"),
    ]

    async def check() -> None:
        async with worker.listen():
            for target in (None, "Unknown"):
                with pytest.raises(PreflightError, match="target"):
                    await asyncio.to_thread(send, uid, _FILE.model_copy(update={"target": target}))
            portal = _FILE.model_copy(update={"target": "Portal", "step": 1})
            await asyncio.to_thread(send, uid, portal)
            with pytest.raises(PreflightError, match="step"):
                await asyncio.to_thread(send, uid, _submit(steps=steps[::-1]))
            with pytest.raises(PreflightError, match="every target"):
                await asyncio.to_thread(send, uid, _submit(steps=steps))
            _screenshot(worker.inbox / "admin.png", "red")
            admin = _FILE.model_copy(update={"file": "admin.png", "target": "Admin", "step": 2})
            await asyncio.to_thread(send, uid, admin)
            await asyncio.to_thread(send, uid, _submit(steps=steps))

    asyncio.run(check())
    assert [(a.step, a.target) for a in worker.run.artifacts] == [(1, "Portal"), (2, "Admin")]
    assert previews(worker.run) == worker.run.artifacts


def test_diagnostic_and_previous_attempt_cannot_prove_a_pass(worker: RunControl) -> None:
    uid = worker.run.run_id

    async def check() -> None:
        async with worker.listen():
            await asyncio.to_thread(send, uid, _FILE)
            _screenshot(worker.inbox / "blocked.png", "red")
            blocked = _FILE.model_copy(
                update={"file": "blocked.png", "attempt": 2, "purpose": "diagnostic"}
            )
            await asyncio.to_thread(send, uid, blocked)
            for status in ("passed", "failed"):
                with pytest.raises(PreflightError, match="acceptance evidence"):
                    await asyncio.to_thread(send, uid, _submit(status=status))
            await asyncio.to_thread(send, uid, _submit(status="blocked"))

    asyncio.run(check())
    run = worker.store.load(uid)
    assert all(a.purpose == "diagnostic" for a in run.artifacts)
    assert not run.results[0].observations[0].visible
    assert previews(run) == (run.artifacts[-1],)
    assert "Diagnostic" in comment_body(run, "marker")


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg unavailable")
@pytest.mark.parametrize("scenario", ["paired", "platform", "step", "attempt"])
def test_jira_shows_each_current_step_without_mispairing(worker: RunControl, scenario: str) -> None:
    worker.platforms = frozenset({"web", "android"})
    worker.targets = frozenset({("web", "Portal"), ("android", "App")})
    uid = worker.run.run_id
    clip = worker.inbox / "flow.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=32x32:duration=1",
            "-c:v",
            "mpeg4",
            str(clip),
        ],
        check=True,
    )
    steps = [dict(platform="web", action="Save")]
    if scenario in {"step", "platform"}:
        steps.append(dict(platform="android" if scenario == "platform" else "web", action="Open"))

    async def check() -> None:
        async with worker.listen():
            video = _FILE.model_copy(
                update={"file": clip.name, "platform": steps[-1]["platform"], "step": len(steps)}
            )
            await asyncio.to_thread(send, uid, video)
            screen = _FILE.model_copy(
                update={"step": 1, "attempt": 2 if scenario == "attempt" else 1}
            )
            await asyncio.to_thread(send, uid, screen)
            await asyncio.to_thread(send, uid, _submit(steps=steps))

    asyncio.run(check())
    run = worker.store.load(uid)
    worker.store.verify_evidence(run)
    files = previews(run)
    assert len(files) == (1 if scenario == "attempt" else 2)
    assert [a.step for a in files] == ([1] if scenario == "attempt" else [1, len(steps)])
    assert {a.platform for a in files} == {step["platform"] for step in steps}
    if scenario in {"attempt", "platform"}:
        assert run.results[0].observations[0].recording is None
    if scenario == "attempt":
        assert files[0].attempt == 2 and files[0].kind == "screenshot"
        assert run.artifacts[0].purpose == "diagnostic"
    run.jira.attachments.update({a.filename: str(i) for i, a in enumerate(run.artifacts, 1)})
    rendered = jira_report(run, "marker")
    assert len(rendered.links) == len(files)
    for (caption, link), file in zip(rendered.links, files, strict=True):
        assert "TC-001 · Save draft" in caption
        assert ("Android · App" if file.platform == "android" else "Web · Portal") in caption
        assert f"Step {file.step}" in caption
        assert link.endswith("/" + run.jira.attachments[file.filename])
