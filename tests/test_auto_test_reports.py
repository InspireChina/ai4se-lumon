"""Evidence and acceptance checks at the public worker boundary."""

import asyncio
import base64
import json
import os
import plistlib
import shutil
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from PIL import Image
from pydantic import ValidationError

from lumon.auto_test.artifacts import verified_product
from lumon.auto_test.control import Progress, RunControl, Submit, send
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.auto_test.evidence import Attachment
from lumon.auto_test.jira import JiraIssue
from lumon.auto_test.jira_report import comment_body
from lumon.auto_test.model import TestRun as Receipt
from lumon.auto_test.store import RunStore
from lumon.errors import PreflightError

_SECRET = uuid4().hex
_ENCODED = base64.b64encode(_SECRET.encode()).decode()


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
    Image.new("RGB", (32, 20)).save(inbox / "proof.png")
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
def test_manual_receipt_is_reported_without_blocking_or_passing_it(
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
        {"ac_refs": ["AC-2"], "action": "Check the inbox", "expected": "Subject matches"}
    ]

    async def check() -> None:
        async with worker.listen():
            if with_preview:
                await asyncio.to_thread(send, worker.run.run_id, _FILE)
            await asyncio.to_thread(send, worker.run.run_id, Submit(report=payload))

    asyncio.run(check())
    run = worker.store.load(worker.run.run_id).model_copy(update={"status": "completed"})
    assert not run.needs_block_transition
    assert run.acceptance_passed is with_preview
    assert "Check the inbox → Subject matches" in comment_body(run, "marker")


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


@pytest.mark.parametrize("platform", ["android", "ios"])
def test_downloaded_products_require_signature_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    check = AsyncMock()
    monkeypatch.setattr("lumon.auto_test.artifacts.command", check)
    monkeypatch.setattr(
        "lumon.auto_test.artifacts.shutil.which", Mock(return_value="/fixture/apksigner")
    )
    if platform == "android":
        apk = tmp_path / "test.apk"
        apk.touch()
        assert asyncio.run(verified_product(tmp_path, "android", "")) == apk
        assert check.call_args.args[0] == ("/fixture/apksigner", "verify", str(apk))
    else:
        app = tmp_path / "Demo.app"
        app.mkdir()
        (app / "Info.plist").write_bytes(
            plistlib.dumps({"CFBundleIdentifier": "qa.app", "DTPlatformName": "iphonesimulator"})
        )
        with pytest.raises(PreflightError):
            asyncio.run(verified_product(tmp_path, "ios", "different"))
        assert asyncio.run(verified_product(tmp_path, "ios", "qa.app")) == app
        assert check.call_args.args[0] == ("codesign", "--verify", "--deep", str(app))
    check.side_effect = PreflightError("Invalid signature")
    with pytest.raises(PreflightError, match="signature"):
        asyncio.run(verified_product(tmp_path, "android" if platform == "android" else "ios", ""))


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
            ):
                with pytest.raises(PreflightError):
                    await asyncio.to_thread(send, uid, _FILE.model_copy(update=changes))
            await asyncio.to_thread(send, uid, _submit())
        _, path = worker.store.artifact(uid, worker.run.artifacts[0].filename)
        path.write_bytes(bytes(path.stat().st_size))
        with pytest.raises(PreflightError, match="changed"):
            worker.store.verify_evidence(worker.run)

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
