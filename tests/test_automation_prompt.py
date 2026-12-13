"""Built-in automation workflows are packaged documents, not Dashboard settings."""

from pathlib import Path

import pytest

from lumon.agents.agent.prompt import render_automation_prompt
from lumon.errors import AgentConfigError
from lumon.workspace.settings import DeliveryPublishMode


def test_scan_requires_evidence_for_non_ignored_history_and_matches_ignored_candidates() -> None:
    prompt = render_automation_prompt("auto_scan.md", lookback_days="7", result_path="result.json")
    assert "Recheck EVERY non-ignored listed issue" in prompt
    assert "Do not recheck ignored issues" in prompt
    assert "without an issue_reviews entry" in prompt
    assert "before the lookback" in prompt
    assert "issue_reviews" in prompt
    assert "original trigger" in prompt
    assert "all affected paths" in prompt
    assert "Do not claim tests or runtime verification" in prompt
    assert "never implicitly resolved" in prompt
    assert "Agent decides which candidates are genuinely new" in prompt
    assert "duplicate candidate need not also appear in findings" in " ".join(prompt.split())


def test_delivery_document_preserves_literal_platform_text_and_lifecycle() -> None:
    platforms = "Keep $variables and {braces} literal."
    prompt = render_automation_prompt(
        "auto_delivery.md",
        platforms=platforms,
        statuses="null",
        poll_id="poll-123",
        candidate='{"key": "TEST-1"}',
        jira_site="test.atlassian.net",
        trigger_jql='"project = TEST"',
        publish_mode="local",
        target_branch="registered branch",
    )
    assert platforms in prompt
    normalized = " ".join(prompt.split())
    assert "--poll-id poll-123" in prompt
    assert "AUTO_DELIVERY_IDLE" in prompt
    assert "exactly one terminal command" in prompt
    assert "Send no additional notifications." in prompt
    assert "For email output, a preview screenshot is sufficient for Auto Delivery" in normalized
    assert "chromium.launch(headless=True)" in prompt
    assert "offline=True" in prompt
    blocker = normalized.split("## Jira blocker handoff", 1)[1].split("## Final Jira result", 1)[0]
    assert "Use the Story's language" in blocker
    assert blocker.index("**Blocker**") < blocker.index("**Next action**")
    assert blocker.index("**Next action**") < blocker.index("Lumon Delivery Blocker:")
    assert "If the comment contains the marker for this attempt, reuse the saved entry" in blocker
    assert "append the new entry to the full comment body" in blocker
    assert "Preserve the previous entries and markers" in blocker
    assert "twg jira workitem comment update" in blocker
    assert "Create a comment only if this run has no saved ID" in blocker
    handoff = normalized.split("## Final Jira result", 1)[1]
    assert "Use screenshots for static output such as email previews" in handoff
    assert "Identify a way to embed Jira native media before you write the result" in handoff
    assert "replace the links with inline images" in handoff
    assert "Do not post a result with only attachment links" in handoff
    assert "a file `media` node in a `mediaSingle` for each required screenshot" in handoff
    assert "$instructions" not in prompt


def test_delivery_standard_rules_apply_without_custom_instructions() -> None:
    prompt = render_automation_prompt(
        "auto_delivery.md",
        statuses='{"start":"Dev","done":"Done","blocked":"Blocked"}',
        platforms="[]",
        poll_id="poll-123",
        candidate='{"key": "TEST-1", "title": "調整問卷文案"}',
        jira_site="test.atlassian.net",
        trigger_jql='"project = TEST"',
        publish_mode="local",
        target_branch="registered branch",
    )
    rules = " ".join(prompt.split())
    assert "Do not add an issue-type filter" in rules
    assert "Use only a transition ID returned for this Story" in rules
    assert "Read back the status after each move" in rules
    assert "Mock UI evidence cannot establish real service behavior" in rules
    assert "verify inline playback in the saved comment" in rules
    assert "If null, leave Jira status unchanged" in rules
    assert "device-cleanup.json" in rules
    assert "Verify absence and unchanged baseline devices" in rules
    assert "annotate a sequence of screenshots" in rules
    assert "verification_target" in rules
    language = rules.split("## Jira reporting language", 1)[1].split("## Jira blocker", 1)[0]
    assert "every new blocker entry and final result" in language
    assert "Traditional or Simplified" in language
    assert "description and acceptance criteria" in language
    assert "exact Lumon markers unchanged" in language
    assert "Use the Story's language" in rules.split("## Final Jira result", 1)[1]


@pytest.mark.parametrize("mode", list(DeliveryPublishMode))
def test_delivery_uses_explicit_policy_and_selected_story(mode: DeliveryPublishMode) -> None:
    prompt = render_automation_prompt(
        "auto_delivery.md",
        statuses="null",
        platforms="[]",
        poll_id="poll-123",
        candidate='{"key": "TEST-1"}',
        jira_site="test.atlassian.net",
        trigger_jql='"project = TEST AND Flagged = Impediment"',
        publish_mode=mode,
        target_branch='"release"',
    )
    assert f"Saved publish mode: {mode}" in prompt
    normalized = " ".join(prompt.split())
    assert 'Target/base branch: "release"' in prompt
    assert "Read the Technical Plan if it is available" in prompt
    assert "Preserve the opt-in Flag" in prompt
    assert "The saved mode takes precedence over older publication instructions" in prompt
    assert "Do not block publication or handoff on automatic deployments." in normalized
    assert "normal fast-forward push" in prompt
    assert "If the target moved, fetch it and reconcile it in the task worktree" in normalized
    assert "Repeat affected checks. Then retry the normal push" in normalized
    assert "If a push result is unclear, read the remote before you retry" in normalized
    assert "Do not require an unrelated Repository to be current for publication" in normalized
    assert "Follow these recovery steps if older Workspace guidance" in normalized
    assert "preserve the work and record the blocker" in normalized
    assert "--branch <verified-target-branch>" in prompt
    assert "For other modes, record the worktree branch" in normalized
    assert "lumon/delivery-<Story-key>" in prompt
    assert "codex/delivery-" not in prompt
    assert "Do not search the backlog again" in normalized
    assert '"key": "TEST-1"' in prompt


@pytest.mark.parametrize("contents", [None, " \n ", "$missing", "$invalid-placeholder"])
def test_unavailable_or_invalid_document_fails_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str | None
) -> None:
    if contents is not None:
        (tmp_path / "auto_scan.md").write_text(contents, encoding="utf-8")

    def template_directory(_package: str) -> Path:
        return tmp_path

    monkeypatch.setattr("lumon.agents.agent.prompt.files", template_directory)
    with pytest.raises(AgentConfigError, match="Packaged") as failure:
        render_automation_prompt("auto_scan.md", lookback_days="14", result_path="private-path")
    assert "private-path" not in str(failure.value)
