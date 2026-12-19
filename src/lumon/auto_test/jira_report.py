"""Reader-facing results and a stable publication receipt."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from lumon.auto_test.diagnostics import report_text
from lumon.auto_test.model import Artifact, TestRun
from lumon.tools.safety import sanitize_output


@dataclass(frozen=True)
class _Labels:
    verdicts: tuple[str, ...]
    counts: tuple[str, ...]
    finding: str
    simulated: str
    action: str
    gaps: str
    workbook: str
    screenshot: str
    video: str
    missing: str
    manual: str
    manual_note: str
    automatic_pass: str
    no_automation: str


_EN = _Labels(
    ("Acceptance blocked", "Test failed", "Review required", "Tests passed"),
    ("passed", "failed", "need review", "blocked", "not run"),
    "Result",
    "Mock UI only",
    "Next step",
    "Coverage gaps",
    "Full results (Excel)",
    "Screenshot",
    "Recording",
    "available in Lumon",
    "Manual checks",
    "Auto Test did not run or count these steps. No reply or status update is needed for them.",
    "Automated tests passed",
    "No automated cases",
)
_HANT = _Labels(
    ("驗收受阻", "測試失敗", "待複核", "測試通過"),
    ("通過", "失敗", "待複核", "阻塞", "未執行"),
    "實際結果",
    "模擬畫面（Mock）",
    "下一步",
    "待確認",
    "完整結果（Excel）",
    "截圖",
    "錄影",
    "可在 Lumon 查看",
    "手動驗收",
    "以下項目未執行，不計入自動測試結果，無需回覆或更新這些項目的狀態。",
    "自動測試通過",
    "無自動測試用例",
)
_HANS = _Labels(
    ("验收受阻", "测试失败", "待复核", "测试通过"),
    ("通过", "失败", "待复核", "阻塞", "未执行"),
    "实际结果",
    "模拟画面（Mock）",
    "下一步",
    "待确认",
    "完整结果（Excel）",
    "截图",
    "录屏",
    "可在 Lumon 查看",
    "手动验收",
    "以下项目未执行，不计入自动测试结果，无需回复或更新这些项目的状态。",
    "自动测试通过",
    "无自动测试用例",
)


def _labels(run: TestRun) -> _Labels:
    if run.summary:
        return {"en": _EN, "zh-Hant": _HANT, "zh-Hans": _HANS}[run.summary.language]
    if re.search(r"[\u3400-\u9fff]", run.issue_title):
        return _HANT if re.search("[優頁過問動測試顯態驗開體錄]", run.issue_title) else _HANS
    return _EN


def _plain(text: str) -> str:
    line = " ".join(report_text(sanitize_output(text)).split())
    return re.sub(r"[*\x60<>\[\]~\\]", "", line)


def previews(run: TestRun) -> tuple[Artifact, ...]:
    case_id = run.summary.preview_case if run.summary else None
    case = next((r for r in run.primary_results if r.case_id == case_id), None)
    if not case or not case.artifacts:
        return ()
    last = case.artifacts[-1]
    return tuple(
        a
        for a in case.artifacts
        if a.filename.rsplit(".", 1)[0] == last.filename.rsplit(".", 1)[0]
        and a.kind in {"screenshot", "video"}
    )[:2]


def _verdict(run: TestRun, labels: _Labels) -> str:
    statuses = {item.status for item in run.primary_results}
    if run.has_blockers:
        return labels.verdicts[0]
    if "failed" in statuses:
        return labels.verdicts[1]
    if run.needs_block_transition:
        return labels.verdicts[0]
    if run.plan and run.plan.manual_only:
        return labels.no_automation
    if not run.acceptance_passed:
        return labels.verdicts[2]
    return labels.automatic_pass if run.plan and run.plan.manual_checks else labels.verdicts[3]


def _lines(run: TestRun, labels: _Labels) -> list[tuple[str, str]]:
    summary = run.summary
    if summary:
        lines = [(labels.finding, summary.finding)]
        if summary.mock and any(r.simulated for r in run.primary_results):
            lines.append((labels.simulated, summary.mock))
        if summary.next_step:
            lines.append((labels.action, summary.next_step))
        return lines
    lines: list[tuple[str, str]] = []
    if run.detail:
        lines.append((labels.finding, run.detail.splitlines()[0][:220]))
    if run.plan:
        for case, result in zip(run.plan.cases, run.results, strict=True):
            if result.status == "failed":
                lines.append((case.title[:100], f"{case.expected[:100]} → {result.detail[:100]}"))
                break
        if run.plan.gaps:
            lines.append((labels.gaps, run.plan.gaps[0][:160]))
    return lines


@dataclass(frozen=True)
class Report:
    title: str
    lines: list[tuple[str, str]]
    counts: str
    links: list[tuple[str, str]]
    marker: str
    preview_title: str = ""

    def markdown(self) -> str:
        parts = [f"## {self.title}"]
        parts.extend(f"**{label}**  {text}" for label, text in self.lines)
        if self.counts:
            parts.append(self.counts)
        parts.extend(f"[{caption}]({url})" for caption, url in self.links)
        parts.append(self.marker)
        return "\n\n".join(parts)

    @property
    def revision(self) -> str:
        return "Auto Test revision " + sha256(self.markdown().encode()).hexdigest()[:20]


def _files(run: TestRun, labels: _Labels) -> list[tuple[str, Artifact]]:
    selected = previews(run)
    files = [(labels.workbook, run.workbook)] if run.workbook else []
    if run.summary and not selected:
        return files
    for case in run.primary_results:
        for file in reversed(case.artifacts):
            if file not in selected and (selected or file.kind != "video"):
                continue
            name = labels.screenshot if file.kind == "screenshot" else labels.video
            scope = " · Mock" if case.simulated else ""
            target = f" · [{_plain(file.target)}]" if file.target else ""
            files.append((f"{name} · {case.case_id}{scope}{target}", file))
    return files[: 4 if run.workbook else 3]


def questions_match(run: TestRun, body: str) -> bool:
    if not run.inquiry:
        return False
    text = _plain(body)
    return all(_plain(q) in text for q in run.inquiry.questions)


def _questions(run: TestRun, labels: _Labels) -> list[tuple[str, str]]:
    if not run.inquiry:
        return []
    title = "Waiting for your reply"
    help_text = (
        "Reply in this thread. Auto Test will rerun on the next poll if all questions are answered."
    )
    if labels is _HANT:
        title = "等待回答"
        help_text = "請直接回覆此留言。Auto Test 會在下次排程檢查回答，資訊齊全後自動重測。"
    elif labels is _HANS:
        title = "等待回答"
        help_text = "请直接回复此留言。Auto Test 会在下次调度检查回答，信息齐全后自动重测。"
    return [
        (title, help_text),
        *((f"Q{i}", _plain(q)) for i, q in enumerate(run.inquiry.questions, 1)),
    ]


def report(run: TestRun, marker: str) -> Report:
    labels = _labels(run)
    lines = [(_plain(label), _plain(text)) for label, text in _lines(run, labels)]
    if run.plan and run.plan.manual_checks:
        lines.append((labels.manual, labels.manual_note))
        for number, check in enumerate(run.plan.manual_checks, 1):
            lines.append((f"{number}.", f"{_plain(check.action)} → {_plain(check.expected)}"))
    lines.extend(_questions(run, labels))
    statuses = ("passed", "failed", "review", "blocked", "not_run")
    counts = (
        " · ".join(
            f"{sum(r.status == status for r in run.primary_results)} {name}"
            for status, name in zip(statuses, labels.counts, strict=True)
            if status != "not_run" or any(r.status == status for r in run.primary_results)
        )
        if run.primary_results
        else ""
    )
    links: list[tuple[str, str]] = []
    for caption, file in _files(run, labels):
        identifier = run.jira.attachments.get(file.filename, "")
        if identifier.isdecimal():
            links.append(
                (caption, f"https://{run.jira_site}/rest/api/3/attachment/content/{identifier}")
            )
        else:
            lines.append((caption, labels.missing))
    return Report(
        f"Auto Test · {_verdict(run, labels)}", lines, counts, links, marker, _preview_title(run)
    )


def _preview_title(run: TestRun) -> str:
    if not run.plan or not run.summary or not run.summary.preview_case:
        return ""
    for case, outcome in zip(run.plan.cases, run.results, strict=False):
        if outcome.case_id == run.summary.preview_case and not outcome.superseded_by:
            return _plain(case.title)[:160]
    return ""


def comment_body(run: TestRun, marker: str) -> str:
    result = report(run, marker)
    return f"{result.markdown()}\n\n{result.revision}"
