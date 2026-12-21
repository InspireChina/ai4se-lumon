"""Reader-facing results and a stable publication receipt."""

from __future__ import annotations

import re
from dataclasses import dataclass
from hashlib import sha256

from lumon.auto_test.diagnostics import redact_diagnostic, report_text
from lumon.auto_test.model import Artifact, Case, CaseResult, TestRun
from lumon.tools.safety import sanitize_output


@dataclass(frozen=True)
class _Labels:
    verdicts: tuple[str, ...]
    counts: tuple[str, ...]
    simulated: str
    action: str
    gaps: str
    sections: tuple[str, ...]
    expected: str
    actual: str
    more: str
    screenshot: str
    video: str
    diagnostic: str
    step: str
    missing: str
    manual: str
    manual_note: str
    automatic_pass: str
    no_automation: str


_EN = _Labels(
    ("Acceptance blocked", "Test failed", "Review required", "Tests passed"),
    ("passed", "failed", "need review", "blocked", "not run"),
    "Mock UI only",
    "Next step",
    "Coverage gaps",
    ("Passed", "Failed", "Needs review", "Blocked", "Not run"),
    "Expected",
    "Observed",
    "More details in Lumon",
    "Screenshot",
    "Recording",
    "Diagnostic",
    "Step",
    "available in Lumon",
    "Manual checks",
    "Auto Test did not run or count these steps. No reply or status update is needed for them.",
    "Automated tests passed",
    "Manual checks only",
)
_HANT = _Labels(
    ("驗收受阻", "測試失敗", "待複核", "測試通過"),
    ("通過", "失敗", "待複核", "阻塞", "未執行"),
    "模擬畫面（Mock）",
    "下一步",
    "待確認",
    ("通過", "失敗", "待複核", "阻塞", "未執行"),
    "預期",
    "實際",
    "其餘內容請見 Lumon",
    "截圖",
    "錄影",
    "診斷",
    "步驟",
    "可在 Lumon 查看",
    "手動驗收",
    "以下項目由人工核對，不計入自動測試結果，無需回覆或更新狀態。",
    "自動測試通過",
    "僅需手動驗收",
)
_HANS = _Labels(
    ("验收受阻", "测试失败", "待复核", "测试通过"),
    ("通过", "失败", "待复核", "阻塞", "未执行"),
    "模拟画面（Mock）",
    "下一步",
    "待确认",
    ("通过", "失败", "待复核", "阻塞", "未执行"),
    "预期",
    "实际",
    "其余内容请见 Lumon",
    "截图",
    "录屏",
    "诊断",
    "步骤",
    "可在 Lumon 查看",
    "手动验收",
    "以下项目由人工核对，不计入自动测试结果，无需回复或更新状态。",
    "自动测试通过",
    "仅需手动验收",
)


def _labels(run: TestRun) -> _Labels:
    if run.summary:
        return {"en": _EN, "zh-Hant": _HANT, "zh-Hans": _HANS}[run.summary.language]
    if re.search(r"[\u3400-\u9fff]", run.issue_title):
        return _HANT if re.search("[優頁過問動測試顯態驗開體錄]", run.issue_title) else _HANS
    return _EN


def _plain(text: str) -> str:
    line = " ".join(report_text(redact_diagnostic(text, sanitize_output)).split())
    return re.sub(r"[*\x60<>\[\]~\\]", "", line)


def previews(run: TestRun) -> tuple[Artifact, ...]:
    case_id = run.summary.preview_case if run.summary else None
    case = next((r for r in run.primary_results if r.case_id == case_id), None)
    if not case or not case.artifacts:
        return ()
    if case.artifacts[-1].sha256:
        # Old independent uploads lack a step or attempt. Never infer a pair from order.
        last = max(
            reversed(case.artifacts),
            key=lambda f: (f.purpose == "acceptance", f.attempt or 0, f.step or 0),
        )
        if last.step is None or last.attempt is None:
            return (last,)
        group = (last.platform, last.target, last.step, last.attempt, last.purpose)
        selected: dict[str, Artifact] = {}
        for file in case.artifacts:
            if (file.platform, file.target, file.step, file.attempt, file.purpose) == group:
                selected[file.kind] = file
        return tuple(selected.values())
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
    if run.report and run.report.manual_only:
        return labels.no_automation
    if not run.acceptance_passed:
        return labels.verdicts[2]
    return labels.automatic_pass if run.report and run.report.manual_checks else labels.verdicts[3]


def _short(text: str, limit: int) -> str:
    text = _plain(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


@dataclass(frozen=True)
class Section:
    heading: str
    items: tuple[str, ...]
    note: str = ""


_STATUSES = ("passed", "failed", "review", "blocked", "not_run")
_PLATFORMS = {"web": "Web", "ios": "iOS", "android": "Android"}


def _case_line(case: Case, result: CaseResult, labels: _Labels, limit: int) -> str:
    platforms = " + ".join(_PLATFORMS[p] for p in case.platforms)
    line = f"{result.case_id} · {platforms} · {_short(case.title, limit)}"
    if result.status not in {"failed", "review"} or result.simulated:
        return line
    # Only include an actual observation. Detail can contain internal diagnostics.
    observation = next((item for item in reversed(result.observations) if not item.matched), None)
    if not observation:
        return line
    expected = _short(observation.expected or case.expected, limit)
    actual = _short(observation.actual, limit)
    return f"{line} — {labels.expected} {expected} → {labels.actual} {actual}"


def _sections(run: TestRun, labels: _Labels) -> list[Section]:
    acceptance = run.report
    if not acceptance:
        return []
    groups: dict[str, list[str]] = {}
    # Leave space for the summary, questions, manual checks and evidence in a single comment.
    limit = min(180, 4200 // max(1, len(run.primary_results)))
    for case, outcome in zip(acceptance.cases, run.results, strict=False):
        if outcome.superseded_by:
            continue
        key = "mock" if outcome.simulated else outcome.status
        line = _case_line(case, outcome, labels, limit)
        if outcome.simulated:
            line += " · " + labels.sections[_STATUSES.index(outcome.status)]
        groups.setdefault(key, []).append(line)

    sections: list[Section] = []
    for status in ("failed", "blocked", "review", "not_run", "passed"):
        if status in groups:
            heading = labels.sections[_STATUSES.index(status)]
            sections.append(Section(heading, tuple(groups[status])))
    if "mock" in groups:
        note = _plain(run.summary.mock) if run.summary and run.summary.mock else ""
        sections.append(Section(labels.simulated, tuple(groups["mock"]), note))
    gaps = [_short(gap, 220) for gap in dict.fromkeys(acceptance.gaps) if gap.strip()]
    if gaps:
        if len(gaps) > 5:
            gaps[5:] = [f"+{len(gaps) - 5} · {labels.more}"]
        sections.append(Section(labels.gaps, tuple(gaps)))
    if acceptance.manual_checks:
        size = min(300, 2300 // len(acceptance.manual_checks))
        items = tuple(
            _short(item.action, size) + " → " + _short(item.expected, size)
            for item in acceptance.manual_checks
        )
        sections.append(Section(labels.manual, items, labels.manual_note))
    return sections


@dataclass(frozen=True)
class Report:
    title: str
    finding: str
    lines: list[tuple[str, str]]
    counts: str
    sections: list[Section]
    links: list[tuple[str, str]]
    marker: str
    preview_title: str = ""

    def markdown(self) -> str:
        parts = [f"## {self.title}"]
        if self.counts:
            parts.append(self.counts)
        if self.finding:
            parts.append(self.finding)
        parts.extend(f"**{label}**  {text}" for label, text in self.lines)
        for section in self.sections:
            parts.append(f"**{section.heading}**")
            if section.note:
                parts.append(section.note)
            parts.append("\n".join(f"- {item}" for item in section.items))
        parts.extend(f"[{caption}]({url})" for caption, url in self.links)
        parts.append(self.marker)
        return "\n\n".join(parts)

    @property
    def revision(self) -> str:
        return "Auto Test revision " + sha256(self.markdown().encode()).hexdigest()[:20]


def _files(run: TestRun, labels: _Labels) -> list[tuple[str, Artifact]]:
    selected = previews(run)
    files: list[tuple[str, Artifact]] = []
    if run.summary and not selected:
        return files
    titles = (
        {
            result.case_id: _short(case.title, 90)
            for case, result in zip(run.report.cases, run.results, strict=False)
        }
        if run.report
        else {}
    )
    for case in run.primary_results:
        for file in reversed(case.artifacts):
            if file not in selected and (selected or file.kind != "video"):
                continue
            name = labels.screenshot if file.kind == "screenshot" else labels.video
            caption = [
                name,
                case.case_id,
                titles.get(case.case_id),
                _PLATFORMS[file.platform] if file.platform else None,
                _plain(file.target) if file.target else None,
                f"{labels.step} {file.step}" if file.step else None,
                f"#{file.attempt}" if file.attempt and file.attempt > 1 else None,
                "Mock" if case.simulated else None,
                labels.diagnostic
                if file.purpose == "diagnostic" or case.status in {"blocked", "not_run"}
                else None,
            ]
            files.append((" · ".join(part for part in caption if part), file))
    return files[:3]


def questions_match(run: TestRun, body: str) -> bool:
    if not run.inquiry:
        return False
    text = _plain(body)
    return all(_plain(q) in text for q in run.inquiry.questions)


def _questions(run: TestRun, labels: _Labels) -> list[tuple[str, str]]:
    if not run.inquiry:
        return []
    title = "Waiting for your reply"
    help_text = "Reply here with one answer per line (Q1: answer). Answer all questions to rerun."
    if labels is _HANT:
        title = "等待回答"
        help_text = "請回覆此留言，每行一題（Q1：答案）。答完後自動重測。"
    elif labels is _HANS:
        title = "等待回答"
        help_text = "请回复此留言，每行一题（Q1：答案）。答完后自动重测。"
    return [
        (title, help_text),
        *((f"Q{i}", _plain(q)) for i, q in enumerate(run.inquiry.questions, 1)),
    ]


def report(run: TestRun, marker: str) -> Report:
    labels = _labels(run)
    lines: list[tuple[str, str]] = []
    finding = _short(run.detail.splitlines()[0], 220) if run.detail else ""
    if run.summary:
        finding = _plain(run.summary.finding)
        if run.summary.next_step:
            lines.append((labels.action, _plain(run.summary.next_step)))
    lines.extend(_questions(run, labels))
    results = run.primary_results

    def count_label(count: int, name: str) -> str:
        if labels is _EN:
            return f"{count} {name}"
        unit = "項" if labels is _HANT else "项"
        return f"{name} {count} {unit}"

    counts = [
        count_label(count, name)
        for status, name in zip(_STATUSES, labels.counts, strict=True)
        if (count := sum(item.status == status and not item.simulated for item in results))
    ]
    if simulated := sum(item.simulated is True for item in results):
        counts.append(count_label(simulated, "Mock"))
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
        f"Auto Test · {_verdict(run, labels)}",
        finding,
        lines,
        " · ".join(counts),
        _sections(run, labels),
        links,
        marker,
        _preview_title(run),
    )


def _preview_title(run: TestRun) -> str:
    if not run.report or not run.summary or not run.summary.preview_case:
        return ""
    for case, outcome in zip(run.report.cases, run.results, strict=False):
        if outcome.case_id == run.summary.preview_case and not outcome.superseded_by:
            return _plain(case.title)[:160]
    return ""


def comment_body(run: TestRun, marker: str) -> str:
    result = report(run, marker)
    return f"{result.markdown()}\n\n{result.revision}"
