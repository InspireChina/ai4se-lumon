"""Reader-facing results and a stable publication receipt."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from lumon.auto_test.diagnostics import redact_diagnostic, report_text
from lumon.auto_test.model import Artifact, Case, CaseResult, ManualCase, ManualCheck, TestRun
from lumon.tools.safety import sanitize_output

_CASE_TEXT_BUDGET = 22_000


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
    preconditions: str
    steps: str
    backend_evidence: str
    criteria: str
    more: str
    screenshot: str
    video: str
    diagnostic: str
    step: str
    missing: str
    manual: str
    manual_note: str
    manual_pending: str
    manual_reply: str
    automatic_pass: str
    no_automation: str
    manual_reason: str
    test_data: str


_EN = _Labels(
    ("Acceptance blocked", "Test failed", "Review required", "Tests passed"),
    ("passed", "failed", "need review", "blocked", "not run"),
    "Mock UI only",
    "Next step",
    "Coverage gaps",
    ("Passed", "Failed", "Needs review", "Blocked", "Not run"),
    "Expected",
    "Observed",
    "Preconditions",
    "Steps",
    "Backend evidence",
    "AC",
    "More details in Lumon",
    "Screenshot",
    "Recording",
    "Diagnostic",
    "Step",
    "available in Lumon",
    "Manual checks",
    "Manual verification is required. Issue moves to Block until confirmed.",
    "pending manual testing",
    "Report manual results here. Replies to this report do not trigger a retest.",
    "Automated tests passed",
    "Manual checks only",
    "Why manual testing is needed",
    "Test data",
)
_HANT = _Labels(
    ("驗收受阻", "測試失敗", "待複核", "測試通過"),
    ("通過", "失敗", "待複核", "阻塞", "未執行"),
    "模擬畫面（Mock）",
    "下一步",
    "待確認",
    ("通過", "失敗", "待複核", "阻塞", "未執行"),
    "預期結果",
    "實際結果",
    "前置條件",
    "操作步驟",
    "後端證據",
    "驗收標準",
    "其餘內容請見 Lumon",
    "截圖",
    "錄影",
    "診斷",
    "步驟",
    "可在 Lumon 查看",
    "手動驗收",
    "以下項目需人工核驗；完成前卡片轉至阻塞狀態。",
    "待手工測試",
    "請在此回報手工測試結果。回覆本報告不會觸發補測。",
    "自動測試通過",
    "僅需手動驗收",
    "手工測試原因",
    "測試資料",
)
_HANS = _Labels(
    ("验收受阻", "测试失败", "待复核", "测试通过"),
    ("通过", "失败", "待复核", "阻塞", "未执行"),
    "模拟画面（Mock）",
    "下一步",
    "待确认",
    ("通过", "失败", "待复核", "阻塞", "未执行"),
    "预期结果",
    "实际结果",
    "前置条件",
    "操作步骤",
    "后端证据",
    "验收标准",
    "其余内容请见 Lumon",
    "截图",
    "录屏",
    "诊断",
    "步骤",
    "可在 Lumon 查看",
    "手动验收",
    "以下项目需人工核验；完成前卡片转至阻塞状态。",
    "待手工测试",
    "请在此反馈手工测试结果。回复本报告不会触发补测。",
    "自动测试通过",
    "仅需手动验收",
    "手工测试原因",
    "测试数据",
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


def _meaningful(text: str) -> str:
    cleaned = _plain(text)
    return "" if re.fullmatch(r"[-–—]+", cleaned) else cleaned


def previews(run: TestRun) -> tuple[Artifact, ...]:
    return tuple(file for case in run.primary_results for file in case_previews(case))


def case_previews(case: CaseResult) -> tuple[Artifact, ...]:
    """Show all acceptance media captures from the last attempt in step order."""
    media = tuple(file for file in case.artifacts if file.kind in {"screenshot", "video"})
    if not media:
        return ()
    if media[-1].sha256:
        latest = max(file.attempt or 0 for file in media)
        current = [file for file in media if (file.attempt or 0) == latest]
        proof = [file for file in current if file.purpose == "acceptance"]
        if proof:
            return tuple(sorted(proof, key=lambda file: file.step or 0))
        # A diagnostic can explain a blocker, but must never stand in for a pass.
        return (current[-1],) if case.status != "passed" else ()
    # Legacy recordings and screenshots were paired by their shared filename stem.
    last = media[-1]
    return tuple(
        a
        for a in media
        if a.filename.rsplit(".", 1)[0] == last.filename.rsplit(".", 1)[0]
        and a.kind in {"screenshot", "video"}
    )[:2]


def case_records(case: CaseResult) -> tuple[Artifact, ...]:
    """Return structured backend evidence records for the latest attempt in step order."""
    records = tuple(file for file in case.artifacts if file.kind == "record")
    if not records:
        return ()
    latest = max(file.attempt or 0 for file in records)
    current = [file for file in records if (file.attempt or 0) == latest]
    proof = [file for file in current if file.purpose == "acceptance"]
    selected = proof if proof else (current if case.status != "passed" else [])
    return tuple(sorted(selected, key=lambda file: file.step or 0))


def _verdict(run: TestRun, labels: _Labels) -> str:
    statuses = {item.status for item in run.primary_results}
    if run.has_blockers:
        return labels.verdicts[0]
    if "failed" in statuses:
        return labels.verdicts[1]
    if run.report and run.report.manual_only:
        return labels.no_automation
    if bool(run.results) and all(case.simulated is True for case in run.primary_results):
        return labels.verdicts[0]
    if not run.acceptance_passed:
        if (
            run.report
            and run.report.manual_checks
            and not run.report.gaps
            and not any(ac.gap for ac in run.report.criteria)
            and bool(run.primary_results)
            and all(
                item.status == "passed" and item.simulated is False for item in run.primary_results
            )
        ):
            return labels.automatic_pass
        return labels.verdicts[2]
    return labels.verdicts[3]


def _short(text: str, limit: int) -> str:
    text = _plain(text)
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


class Badge(StrEnum):
    PASSED = "✅"
    FAILED = "❌"
    MANUAL = "🟠"


_OUTCOMES = {"passed": Badge.PASSED, "failed": Badge.FAILED}


@dataclass(frozen=True)
class ResultText:
    """Keep the status separate from the user's title, even when it contains separators."""

    label: str
    badge: Badge | None = None
    suffix: str = ""

    def render(self, *, icons: bool) -> str:
        prefix = f"{self.badge} " if icons and self.badge else ""
        return f"{prefix}{self.label}{self.suffix}"


@dataclass(frozen=True)
class Section:
    heading: str
    items: tuple[ResultText, ...]
    note: str = ""


@dataclass(frozen=True)
class CaseReport:
    heading: ResultText
    meta: str
    fields: tuple[tuple[str, str], ...]
    steps: tuple[str, ...]
    outcome_fields: tuple[tuple[str, str], ...] = ()
    records: tuple[str, ...] = ()

    def text_size(self) -> int:
        return (
            len(self.heading.render(icons=False))
            + len(self.meta)
            + sum(
                len(label) + len(value) + 4 for label, value in (*self.fields, *self.outcome_fields)
            )
            + sum(len(step) + 4 for step in self.steps)
            + sum(len(record) + 4 for record in self.records)
        )


_STATUSES = ("passed", "failed", "review", "blocked", "not_run")
_CASE_ORDER = {"failed": 0, "blocked": 1, "review": 2, "not_run": 3, "passed": 4}
_PLATFORMS = {"web": "Web", "ios": "iOS", "android": "Android", "backend": "Backend"}


def _platform_label(platform: str, target: str | None) -> str:
    base = _PLATFORMS[platform]
    cleaned = _plain(target) if target else ""
    return f"{base} · {cleaned}" if cleaned else base


def _case_observation(result: CaseResult) -> tuple[str, str]:
    """Use only recorded observations. Case detail may hold internal diagnostics."""
    for observation in reversed(result.observations):
        actual = _plain(observation.actual)
        if actual:
            return _plain(observation.expected), actual
    return "", ""


def _case_heading(result: CaseResult, labels: _Labels, platforms: str, title: str) -> ResultText:
    status_text = labels.sections[_STATUSES.index(result.status)]
    if result.simulated:
        status_text = f"{labels.simulated} · {status_text}"
    return ResultText(
        f"{result.case_id} · {status_text}",
        _OUTCOMES.get(result.status) if result.simulated is False else None,
        f" · {platforms} · {title}",
    )


def _build_case_report(case: Case, result: CaseResult, labels: _Labels) -> CaseReport:
    targets = tuple(dict.fromkeys(_platform_label(p, t) for p, t in case.targets()))
    heading = _case_heading(result, labels, " + ".join(targets), _short(case.title, 180))
    meta = f"{labels.criteria}: {', '.join(case.ac_refs)}" if case.ac_refs else ""

    fields: list[tuple[str, str]] = []
    if preconditions := _meaningful(case.preconditions):
        fields.append((labels.preconditions, _short(preconditions, 500)))
    outcome_fields: list[tuple[str, str]] = []
    obs_expected, obs_actual = _case_observation(result)
    expected = obs_expected or _plain(case.expected)
    if expected:
        outcome_fields.append((labels.expected, _short(expected, 600)))
    if obs_actual:
        outcome_fields.append((labels.actual, _short(obs_actual, 600)))

    multi_target = len(targets) > 1
    steps = tuple(
        (
            f"[{_platform_label(step.platform, step.target)}] {_short(step.action, 350)}"
            if multi_target
            else _short(step.action, 350)
        )
        for step in case.steps
    )
    records = tuple(
        " · ".join(
            part
            for part in (
                f"{labels.step} {file.step}" if file.step else None,
                _plain(file.target) if file.target else None,
                _short(file.summary or file.filename, 500),
            )
            if part
        )
        for file in case_records(result)
    )
    return CaseReport(
        heading=heading,
        meta=meta,
        fields=tuple(fields),
        steps=steps,
        outcome_fields=tuple(outcome_fields),
        records=records,
    )


def _compact_case_line(case: Case, result: CaseResult, labels: _Labels, limit: int) -> ResultText:
    platforms = " + ".join(_PLATFORMS[p] for p in case.platforms)
    return _case_heading(result, labels, platforms, _short(case.title, limit))


def _manual_case(case: ManualCase, labels: _Labels) -> CaseReport:
    steps: list[str] = []
    for step in case.steps:
        platform = step.platform or case.primary_platform
        target = step.target
        if platform == case.primary_platform and target is None:
            target = case.target
        prefix = ""
        if (platform, target) != (case.primary_platform, case.target):
            prefix = f"[{_platform_label(platform, target)}] "
        steps.append(f"{prefix}{_plain(step.action)} → {_plain(step.expected)}")
    return CaseReport(
        heading=ResultText(
            f"{case.case_id} · {labels.manual}", Badge.MANUAL, f" · {_plain(case.title)}"
        ),
        meta=" · ".join(
            (
                ", ".join(case.ac_refs),
                _platform_label(case.primary_platform, case.target),
                _plain(case.environment),
            )
        ),
        fields=(
            (labels.manual_reason, _plain(case.reason)),
            (labels.preconditions, " · ".join(map(_plain, case.preconditions))),
            (labels.test_data, " · ".join(map(_plain, case.test_data))),
        ),
        steps=tuple(steps),
        records=(),
    )


def _cases_and_sections(run: TestRun, labels: _Labels) -> tuple[list[CaseReport], list[Section]]:
    acceptance = run.report
    if not acceptance:
        return [], []
    pairs = [
        (case, outcome)
        for case, outcome in zip(acceptance.cases, run.results, strict=False)
        if not outcome.superseded_by
    ]
    pairs.sort(
        key=lambda pair: (
            1 if pair[1].simulated else 0,
            _CASE_ORDER.get(pair[1].status, 9),
        )
    )
    # Reserve the tester's instructions before spending the remaining space on automation.
    detailed = [
        _manual_case(item, labels)
        for item in acceptance.manual_checks
        if isinstance(item, ManualCase)
    ]
    overflow_lines: list[ResultText] = []
    compact_limit = min(120, 4000 // max(1, len(pairs)))
    # Reserve space so even an 80-case run lists every case ID within Jira's comment limit.
    budget = max(2000, _CASE_TEXT_BUDGET - len(pairs) * (compact_limit + 40))
    used = sum(item.text_size() + 48 for item in detailed)
    for case, outcome in pairs:
        entry = _build_case_report(case, outcome, labels)
        size = entry.text_size()
        if detailed and used + size > budget:
            overflow_lines.append(_compact_case_line(case, outcome, labels, compact_limit))
            continue
        detailed.append(entry)
        used += size

    sections: list[Section] = []
    if overflow_lines:
        sections.append(Section(labels.more, tuple(overflow_lines)))
    if run.summary and run.summary.mock and any(outcome.simulated for _, outcome in pairs):
        sections.append(Section(labels.simulated, (ResultText(_plain(run.summary.mock)),)))
    gaps = [_short(gap, 220) for gap in dict.fromkeys(acceptance.gaps) if gap.strip()]
    if gaps:
        if len(gaps) > 5:
            gaps[5:] = [f"+{len(gaps) - 5} · {labels.more}"]
        sections.append(Section(labels.gaps, tuple(ResultText(gap) for gap in gaps)))
    legacy = [item for item in acceptance.manual_checks if isinstance(item, ManualCheck)]
    if legacy:
        size = min(300, 2300 // len(legacy))
        items = tuple(
            ResultText(_short(item.action, size) + " → " + _short(item.expected, size))
            for item in legacy
        )
        sections.append(Section(labels.manual, items, labels.manual_note))
    return detailed, sections


def _files(run: TestRun, labels: _Labels) -> list[tuple[str, Artifact]]:
    files: list[tuple[str, Artifact]] = []
    titles = (
        {
            result.case_id: _short(case.title, 90)
            for case, result in zip(run.report.cases, run.results, strict=False)
        }
        if run.report
        else {}
    )
    for case in run.primary_results:
        for file in case_previews(case):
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
    return files


@dataclass(frozen=True)
class Report:
    title: str
    finding: str
    lines: list[tuple[str, str]]
    counts: tuple[ResultText, ...]
    cases: list[CaseReport]
    sections: list[Section]
    links: list[tuple[str, str]]
    marker: str
    manual_label: str
    screenshot_ids: frozenset[str] = frozenset()
    steps_label: str = "Steps"
    backend_evidence_label: str = "Backend evidence"

    def markdown(self) -> str:
        return self._markdown(receipt=False)

    def _markdown(self, *, receipt: bool) -> str:
        icons = not receipt
        parts = [f"## {self.title}"]
        if self.counts:
            parts.append(" · ".join(count.render(icons=icons) for count in self.counts))
        if self.finding:
            parts.append(self.finding)
        parts.extend(f"**{label}**  {text}" for label, text in self.lines)
        for case in self.cases:
            parts.append(f"### {case.heading.render(icons=icons)}")
            if case.meta:
                parts.append(case.meta)
            parts.extend(f"**{label}**  {value}" for label, value in case.fields)
            outcomes = [f"**{label}**  {value}" for label, value in case.outcome_fields]
            if receipt:
                parts.extend(outcomes)
            if case.steps:
                parts.append(f"**{self.steps_label}**")
                parts.append("\n".join(f"{i}. {step}" for i, step in enumerate(case.steps, 1)))
            if not receipt:
                parts.extend(outcomes)
            if case.records:
                parts.append(f"**{self.backend_evidence_label}**")
                parts.append("\n".join(f"- {record}" for record in case.records))
        for section in self.sections:
            parts.append(f"**{section.heading}**")
            if section.note:
                parts.append(section.note)
            parts.append("\n".join(f"- {item.render(icons=icons)}" for item in section.items))
        parts.extend(f"[{caption}]({url})" for caption, url in self.links)
        parts.append(self.marker)
        return "\n\n".join(parts)

    @property
    def revision(self) -> str:
        # Preserve the original field order and omit icons so retries still match older receipts.
        digest = sha256(self._markdown(receipt=True).encode()).hexdigest()
        return "Auto Test revision " + digest[:20]


def questions_match(run: TestRun, body: str) -> bool:
    if not run.inquiry:
        return False
    if run.jira.publication_version == 1:
        text = _plain(body)
        return all(_plain(q) in text for q in run.inquiry.questions)
    # ADF can separate a bold question number from its text. Compare the whole
    # numbered list, even if an edit left the original revision marker intact.
    content, _, _ = body.partition(f"Lumon Auto Test questions {run.run_id}")
    expected = " ".join(f"Q{i} {_plain(q)}" for i, q in enumerate(run.inquiry.questions, 1))
    return " ".join(_plain(content).split()).endswith(" ".join(expected.split()))


def _questions(run: TestRun, labels: _Labels) -> list[tuple[str, str]]:
    if not run.inquiry:
        return []
    title = "Waiting for your reply"
    help_text = "Reply here with the missing details. Auto Test will check your reply."
    if labels is _HANT:
        title = "等待回答"
        help_text = "請直接回覆此留言，Auto Test 會根據回覆判斷能否繼續驗收。"
    elif labels is _HANS:
        title = "等待回答"
        help_text = "请直接回复此留言，Auto Test 会根据回复判断能否继续验收。"
    return [
        (title, help_text),
        *((f"Q{i}", _plain(q)) for i, q in enumerate(run.inquiry.questions, 1)),
    ]


def question_body(run: TestRun) -> str:
    """Give each run its own root, independent of report and attachment revisions."""
    header, *questions = _questions(run, _labels(run))
    title, instruction = header
    parts = [f"## Auto Test · {title}", instruction]
    parts.extend(f"**{label}**  {question}" for label, question in questions)
    parts.append(f"Lumon Auto Test questions {run.run_id}")
    body = "\n\n".join(parts)
    return f"{body}\n\nAuto Test questions revision {sha256(body.encode()).hexdigest()[:20]}"


def report(run: TestRun, marker: str) -> Report:
    labels = _labels(run)
    lines: list[tuple[str, str]] = []
    finding = _short(run.detail.splitlines()[0], 220) if run.detail else ""
    if run.summary:
        finding = _plain(run.summary.finding)
        if run.summary.next_step:
            lines.append((labels.action, _plain(run.summary.next_step)))
    if run.jira.publication_version == 1:
        lines.extend(_questions(run, labels))
    results = run.primary_results

    def count_label(count: int, name: str) -> str:
        if labels is _EN:
            return f"{count} {name}"
        unit = "項" if labels is _HANT else "项"
        return f"{name} {count} {unit}"

    counts: list[ResultText] = []
    for status, name in zip(_STATUSES, labels.counts, strict=True):
        group = [item for item in results if item.status == status and not item.simulated]
        if group:
            real = all(item.simulated is False for item in group)
            badge = _OUTCOMES.get(status) if real else None
            counts.append(ResultText(count_label(len(group), name), badge))
    if simulated := sum(item.simulated is True for item in results):
        counts.append(ResultText(count_label(simulated, "Mock")))
    if run.report and run.report.manual_checks and run.jira.publication_version == 2:
        pending = count_label(len(run.report.manual_checks), labels.manual_pending)
        counts.append(ResultText(pending, Badge.MANUAL))
        lines.append((labels.manual, labels.manual_reply))
    cases, sections = _cases_and_sections(run, labels)
    links: list[tuple[str, str]] = []
    screenshot_ids: set[str] = set()
    for caption, file in _files(run, labels):
        identifier = run.jira.attachments.get(file.filename, "")
        if identifier.isdecimal():
            if file.kind == "screenshot":
                screenshot_ids.add(identifier)
            links.append(
                (caption, f"https://{run.jira_site}/rest/api/3/attachment/content/{identifier}")
            )
        else:
            lines.append((caption, labels.missing))
    return Report(
        title=f"Auto Test · {_verdict(run, labels)}",
        finding=finding,
        lines=lines,
        counts=tuple(counts),
        cases=cases,
        sections=sections,
        links=links,
        screenshot_ids=frozenset(screenshot_ids),
        marker=marker,
        manual_label=labels.manual,
        steps_label=labels.steps,
        backend_evidence_label=labels.backend_evidence,
    )


def comment_body(run: TestRun, marker: str) -> str:
    result = report(run, marker)
    return f"{result.markdown()}\n\n{result.revision}"
