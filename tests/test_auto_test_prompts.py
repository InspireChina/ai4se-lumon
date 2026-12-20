"""Business data must remain literal when Auto Test assembles a turn."""

import json

import pytest

from lumon.auto_test.prompts import parse_prompt_templates, render_context, render_prompt
from lumon.errors import PreflightError


def test_story_turn_does_not_reinterpret_evidence_or_placeholders() -> None:
    issue = '費用 "$100"\n$tools ${instructions} {{fixture}}'
    brief = 'Read "$jira_evidence" and $workspace_capabilities'
    capabilities = [{"capability_id": "qa-cli", "name": "QA", "brief": brief}]
    prompt = render_context(
        "planning.evidence",
        issue_key="QA-1",
        jira_evidence=issue,
        verified_jira_answers=[],
        jira_reference_text=[],
        unread_jira_attachments=[],
        registered_repositories=[],
        configured_platforms=[],
        configured_web_environment=None,
        configured_ios_repository=None,
        workspace_capabilities=capabilities,
        available_mcp_servers=[],
        qa_fixtures={},
    )
    turn = render_prompt("story.turn", instructions="Plan", tools="[]", prompt=prompt)
    evidence = json.loads(turn.rsplit("evidence (JSON)\n", 1)[1])
    assert evidence["jira_evidence"] == issue
    assert evidence["workspace_capabilities"] == capabilities
    assert evidence["configured_ios_repository"] is None
    assert "{{fixture}}" in render_prompt("planning.plan", answers="", simulator="")


def test_prompt_rejects_unknown_templates_and_incorrect_parameters() -> None:
    with pytest.raises(PreflightError, match="Missing Auto Test template"):
        render_prompt("unknown.prompt")
    with pytest.raises(PreflightError, match="Incorrect variables"):
        render_prompt("planning.evidence")
    with pytest.raises(PreflightError, match="Incorrect variables") as error:
        render_prompt("planning.plan", extra="private evidence")
    assert "private evidence" not in str(error.value)


def test_markdown_sections_preserve_fragment_spacing_and_nested_headings() -> None:
    sections = parse_prompt_templates(
        "demo",
        "## main\n\n### Steps\nUse $$5 and $item.$extra\n\n## extra\n\n\nCheck $item.\n",
    )
    extra = sections["demo.extra"].substitute(item="$item")
    text = sections["demo.main"].substitute(item="stock", extra=extra)
    assert text == "### Steps\nUse $5 and stock.\nCheck $item."
    assert render_prompt("data.mcp").startswith("\nUse only")
    assert render_prompt("ui.reconnect").startswith(" Use reconnect")


@pytest.mark.parametrize(
    "markdown",
    [
        "",
        "Text before the first heading\n## main\nBody",
        "## bad name\nBody",
        "## main\n\n## other\nBody",
        "## main\nFirst\n## main\nSecond",
        "## main\nInvalid $!",
    ],
)
def test_invalid_markdown_fails_before_rendering(markdown: str) -> None:
    with pytest.raises(PreflightError):
        parse_prompt_templates("demo", markdown)
