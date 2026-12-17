"""Bounded Feishu Card 2.0 summary for new and outstanding findings."""

import json
from collections import Counter

from lumon.scan.model import ScanFinding, ScanJiraResult, ScanRun, ScanState
from lumon.tools.safety import sanitize_output

_MAX_BYTES = 18_000
_MAX_DETAILS = 5
_MAX_LEGACY = 15
_LEVELS = ("High", "Medium", "Low")
type Element = dict[str, object]


def _text(text: str, limit: int) -> str:
    clean = " ".join(sanitize_output(text).split())
    if len(clean) > limit:
        clean = clean[: limit - 1] + "…"
    for character in ("\\", "*", "_", "`", "[", "]", "<", ">"):
        clean = clean.replace(character, "\\" + character)
    return clean


def _markdown(content: str) -> Element:
    return {"tag": "markdown", "content": content}


def _panel(title: str, content: str, *, expanded: bool = False) -> Element:
    return {
        "tag": "collapsible_panel",
        "expanded": expanded,
        "header": {"title": {"tag": "plain_text", "content": title}},
        "elements": [_markdown(content)],
    }


def _link(result: ScanJiraResult | None) -> str:
    if (
        result
        and result.jira_key
        and result.jira_url
        and len(result.jira_url) < 300
        and result.jira_url.endswith("/" + result.jira_key)
    ):
        return f" · [{result.jira_key}]({result.jira_url})"
    return ""


def _location(finding: ScanFinding) -> str:
    fields = (_text(finding.file, 90), _text(finding.line_range, 20))
    return ":".join(field for field in fields if field) or "Location unavailable"


def _detail(finding: ScanFinding, jira: ScanJiraResult | None) -> list[Element]:
    return [
        _markdown(
            f"**{finding.severity} · {_text(finding.title, 150)}**{_link(jira)}\n"
            f"{_text(finding.repository, 60)} · {_location(finding)}\n"
            f"**Impact:** {_text(finding.impact, 220)}\n"
            f"**Trigger:** {_text(finding.trigger, 180)}"
        ),
        _panel(
            "View detail",
            f"**Code Snippet:** {_text(finding.code_snippet, 320)}\n"
            f"**Suggestion:** {_text(finding.suggestion, 200)}",
        ),
    ]


def _legacy_line(issue: ScanFinding, run_id: str) -> str:
    note = ""
    if issue.reopened_in == run_id:
        note = " *(reopened)*"
    elif issue.rechecked_in != run_id:
        note = " *(not rechecked this run)*"
    return (
        f"**{issue.severity}** · {_text(issue.repository, 40)} · {_text(issue.title, 100)}"
        f" · {_location(issue)}{_link(issue.jira_result)}{note}"
    )


def _counts(findings: tuple[ScanFinding, ...]) -> str:
    totals = Counter(item.severity for item in findings)
    return " · ".join(f"{level}: **{totals[level]}**" for level in _LEVELS)


def _color(run: ScanRun, legacy: tuple[ScanFinding, ...]) -> str:
    levels = {item.severity for item in (*run.findings, *legacy)}
    if "High" in levels or run.state == ScanState.FAILED:
        return "red"
    if "Medium" in levels or run.failures or run.state == ScanState.COMPLETED_WITH_FAILURES:
        return "orange"
    return "blue" if levels else "green"


def _card(color: str, elements: list[Element]) -> Element:
    return {
        "msg_type": "interactive",
        "card": {
            "schema": "2.0",
            "config": {"wide_screen_mode": True},
            "header": {
                "template": color,
                "title": {
                    "tag": "plain_text",
                    "content": "🔎 Lumon — Code Quality & Security Scan Report",
                },
            },
            "body": {"elements": elements},
        },
    }


def _summary(run: ScanRun, model: str, legacy: tuple[ScanFinding, ...]) -> Element:
    status = run.state.value.replace("_", " ").capitalize()
    return _markdown(
        f"**Overall Summary**\n**New Findings (This Scan)** · {_counts(run.findings)}\n"
        f"**Unresolved Legacy Issues** · **{len(legacy)} Open** · {_counts(legacy)}\n"
        f"{status} · {run.scan_window} · {run.repositories_scanned} repositories"
        f" · {_text(model, 80)}"
    )


def _legacy_panel(lines: list[str], total: int, expanded: bool) -> Element:
    preview = lines.copy()
    if len(lines) < total:
        preview.append(
            f"+{total - len(lines)} more unresolved issues — "
            "view full history & validation details in Lumon Dashboard."
        )
    return _panel("Unresolved Legacy Issues", "\n".join(preview), expanded=expanded)


def build_scan_card(
    run: ScanRun, model: str, legacy: tuple[ScanFinding, ...] = ()
) -> dict[str, object]:
    """Keep totals exact even when the serialized webhook needs a smaller preview."""

    color = _color(run, legacy)
    summary = _summary(run, model, legacy)
    links = {(item.repository, item.finding_id): item for item in run.jira_results}
    ordered = sorted(run.findings, key=lambda item: _LEVELS.index(item.severity))
    details = [
        _detail(item, links.get((item.repository, item.issue_id)))
        for item in ordered[:_MAX_DETAILS]
    ]
    issues = sorted(
        legacy, key=lambda item: (_LEVELS.index(item.severity), item.reopened_in != run.run_id)
    )
    lines = [_legacy_line(item, run.run_id) for item in issues[:_MAX_LEGACY]]
    expanded = any(item.severity == "High" or item.reopened_in == run.run_id for item in issues)
    failures = [_text(item, 180) for item in run.failures[:3]]
    while True:
        elements: list[Element] = [summary, {"tag": "hr"}, _markdown("**New Findings**")]
        for detail in details:
            elements.extend(detail)
        if not ordered:
            elements.append(_markdown("No confirmed new findings."))
        elif len(ordered) > len(details):
            elements.append(_markdown(f"+{len(ordered) - len(details)} more in Lumon Dashboard."))
        if legacy:
            elements.append(_legacy_panel(lines, len(legacy), expanded))
        if failures:
            elements.append(
                _markdown(f"**Failures ({len(run.failures)})**\n" + "\n".join(failures))
            )
        card = _card(color, elements)
        if len(json.dumps(card, ensure_ascii=False).encode()) <= _MAX_BYTES:
            return card
        if len(details) > 1:
            details.pop()
        elif lines:
            lines.pop()
        elif details:
            details.pop()
        else:
            return _card(color, [summary])
