"""Compact, bounded Auto Scan reports for Feishu Card 2.0."""

import json
from collections import Counter
from dataclasses import dataclass

from lumon.scan.model import ScanFinding, ScanJiraResult, ScanRun, ScanState
from lumon.tools.safety import sanitize_output

_MAX_BYTES = 18_000
_MAX_DETAILS = 5
_LEVELS = ("High", "Medium", "Low")
_BADGES = {"High": "red", "Medium": "orange", "Low": "blue"}
type Element = dict[str, object]


@dataclass(frozen=True)
class _Summary:
    headline: str
    aside: str = ""
    note: str = ""
    status: str = "✓ Completed"
    color: str = "blue"
    icon: str = "done_outlined"
    icon_color: str = "green"


def _text(text: str, limit: int) -> str:
    clean = " ".join(sanitize_output(text).split())
    if len(clean) > limit:
        clean = clean[: limit - 1] + "…"
    for character in ("\\", "*", "_", "`", "[", "]"):
        clean = clean.replace(character, "\\" + character)
    return clean.replace("<", "&lt;").replace(">", "&gt;")


def _markdown(content: str) -> Element:
    return {"tag": "markdown", "content": content}


def _notation(content: str) -> Element:
    return {**_markdown(f"<font color='grey'>{content}</font>"), "text_size": "notation"}


def _icon(token: str, color: str) -> Element:
    return {"tag": "standard_icon", "token": token, "color": color}


def _panel(title: str, elements: list[Element]) -> Element:
    return {
        "tag": "collapsible_panel",
        "expanded": False,
        "header": {
            "title": _markdown(title),
            "width": "fill",
            "vertical_align": "center",
            "icon": {**_icon("down-small-ccm_outlined", "grey"), "size": "16px 16px"},
            "icon_position": "right",
            "icon_expanded_angle": 180,
        },
        "vertical_spacing": "8px",
        "elements": elements,
    }


def _link(result: ScanJiraResult | None) -> str:
    if (
        result
        and result.jira_key
        and result.jira_url
        and len(result.jira_url) < 300
        and result.jira_url.endswith("/" + result.jira_key)
    ):
        return f"  ·  [{result.jira_key}]({result.jira_url})"
    return ""


def _location(finding: ScanFinding) -> str:
    fields = (_text(finding.file, 120), _text(finding.line_range, 20))
    return ":".join(field for field in fields if field) or "Location unavailable"


def _field(label: str, content: str) -> Element:
    return {
        "tag": "column_set",
        "flex_mode": "none",
        "columns": [
            {
                "tag": "column",
                "width": "96px",
                "elements": [_markdown(f"<font color='grey'>**{label}**</font>")],
            },
            {
                "tag": "column",
                "width": "weighted",
                "weight": 1,
                "elements": [_markdown(_text(content, 260) or "Not reported")],
            },
        ],
    }


def _detail(
    finding: ScanFinding, jira: ScanJiraResult | None, *, legacy_run: str | None = None
) -> Element:
    badge = f"<text_tag color='{_BADGES[finding.severity]}'>{finding.severity}</text_tag>"
    title = f"{badge}  {_text(finding.title, 150)}"
    if legacy_run is not None:
        if finding.reopened_in == legacy_run:
            title += " *(reopened)*"
        elif finding.rechecked_in != legacy_run:
            title += " *(not rechecked this run)*"
    validation = _text(finding.validation, 160)
    if validation == "Skipped: lightweight review-only mode":
        validation = "Code review only · No runtime test"
    elements = [
        _markdown(f"**{_text(finding.repository, 60)}**{_link(jira)}"),
        _field("Impact", finding.impact),
        _field("Trigger", finding.trigger),
        _field("Cause", finding.root_cause),
        _field("Suggested fix", finding.suggestion),
        _notation(_location(finding)),
    ]
    if validation:
        elements.append(_notation(validation))
    return _panel(title, elements)


def _summary(run: ScanRun, previous: int) -> _Summary:
    count = len(run.findings)
    headline = "No new findings"
    if count:
        headline = "1 new finding" if count == 1 else f"{count} new findings"
    if run.state == ScanState.FAILED:
        return _Summary(
            headline if count else "No results available",
            note="Check the scan log and run the scan again.",
            status="Failed",
            color="red",
            icon="warning_outlined",
            icon_color="red",
        )
    failed = run.repositories_failed
    if failed or run.failures or run.state == ScanState.COMPLETED_WITH_FAILURES:
        aside = ""
        if failed:
            aside = "1 repository unchecked" if failed == 1 else f"{failed} repositories unchecked"
        return _Summary(
            headline,
            aside,
            status="Incomplete",
            color="orange",
            icon="warning_outlined",
            icon_color="orange",
        )
    if not count and not run.repositories_scanned:
        return _Summary(
            "No repositories scanned",
            status="Incomplete",
            color="orange",
            icon="warning_outlined",
            icon_color="orange",
        )
    if count:
        totals = Counter(item.severity for item in run.findings)
        aside = " · ".join(f"{totals[k]} {k.lower()}" for k in _LEVELS if totals[k])
        if previous:
            aside = f"{count + previous} open in total"
        return _Summary(headline, aside, icon="add_outlined", icon_color="blue")
    if previous:
        aside = "1 issue remains open" if previous == 1 else f"{previous} issues remain open"
        return _Summary(headline, aside)
    return _Summary("All clear", note="No new findings or outstanding issues.", color="green")


def _subtitle(run: ScanRun, status: str) -> str:
    window = "Last day" if run.lookback_days == 1 else f"Last {run.lookback_days} days"
    scanned = run.repositories_scanned
    total = scanned + run.repositories_failed
    scope = f"{scanned} of {total}" if run.repositories_failed else str(scanned)
    unit = "repository" if total == 1 else "repositories"
    return f"{status}   ·   {window}   ·   {scope} {unit}"


def _overview(summary: _Summary, failures: tuple[str, ...]) -> list[Element]:
    content = f"**{summary.headline}**"
    if summary.aside:
        content += f"  ·  {summary.aside}"
    if summary.note:
        content += f"\n<font color='grey'>{summary.note}</font>"
    elements = [_markdown(content)]
    elements[0]["icon"] = _icon(summary.icon, summary.icon_color)
    if failures:
        message = "\n".join(_text(item, 180) for item in failures[:3])
        if len(failures) > 1:
            message = f"**Failures ({len(failures)})**\n{message}"
        elements.append(_markdown(message))
    return elements


def _card(run: ScanRun, summary: _Summary, elements: list[Element]) -> Element:
    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {
                "width_mode": "default",
                "update_multi": True,
                "summary": {"content": f"Auto Scan · {summary.status} · {summary.headline}"},
            },
            "header": {
                "template": summary.color,
                "title": {"tag": "plain_text", "content": "Code quality & security scan"},
                "subtitle": {"tag": "plain_text", "content": _subtitle(run, summary.status)},
            },
            "body": {
                "direction": "vertical",
                "padding": "12px 12px 12px 12px",
                "vertical_spacing": "8px",
                "elements": elements,
            },
        },
    }


def _rows(panels: list[Element], total: int, label: str) -> list[Element]:
    rows: list[Element] = []
    for panel in panels:
        if rows:
            rows.append({"tag": "hr"})
        rows.append(panel)
    if total > len(panels):
        rows.append(_markdown(f"+{total - len(panels)} more {label} in Lumon Dashboard."))
    return rows


def build_scan_card(
    run: ScanRun, model: str, legacy: tuple[ScanFinding, ...] = ()
) -> dict[str, object]:
    """Keep totals exact even when the serialized webhook needs a smaller preview."""

    summary = _summary(run, len(legacy))
    overview = _overview(summary, run.failures)
    footer = _notation(_text(model, 80))
    footer["icon"] = _icon("info_outlined", "grey")
    links = {(item.repository, item.finding_id): item for item in run.jira_results}
    ordered = sorted(run.findings, key=lambda item: _LEVELS.index(item.severity))
    details = [
        _detail(item, links.get((item.repository, item.issue_id), item.jira_result))
        for item in ordered[:_MAX_DETAILS]
    ]
    issues = sorted(
        legacy, key=lambda item: (_LEVELS.index(item.severity), item.reopened_in != run.run_id)
    )
    previous = [
        _detail(item, item.jira_result, legacy_run=run.run_id) for item in issues[:_MAX_DETAILS]
    ]
    while True:
        elements = overview.copy()
        if ordered:
            elements.extend([{"tag": "hr"}, *_rows(details, len(ordered), "new findings")])
        if issues:
            rows = _rows(previous, len(issues), "unresolved issues")
            if ordered or run.state == ScanState.FAILED:
                label = "issue" if len(issues) == 1 else "issues"
                rows = [_panel(f"**{len(issues)} previously reported {label}**", rows)]
            elements.extend([{"tag": "hr"}, *rows])
        elements.extend([{"tag": "hr"}, footer])
        card = _card(run, summary, elements)
        if len(json.dumps(card, ensure_ascii=False).encode()) <= _MAX_BYTES:
            return card
        if previous:
            previous.pop()
        elif details:
            details.pop()
        else:
            return _card(run, summary, overview)
