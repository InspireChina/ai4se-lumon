"""Built-in automation workflows are packaged documents, not Dashboard settings."""

from pathlib import Path

import pytest

from lumon.agents.agent.prompt import render_automation_prompt
from lumon.errors import AgentConfigError
from lumon.workspace.settings import DeliveryPublishMode


def test_scan_requires_evidence_for_non_ignored_history_and_matches_ignored_candidates() -> None:
    prompt = render_automation_prompt("auto_scan.md", lookback_days="7", result_path="result.json")
    assert "非忽略历史问题" in prompt
    assert "已忽略（`ignored`）历史问题" in prompt
    assert "不写 `issue_reviews`" in prompt
    assert "含窗口外" in prompt
    assert "issue_reviews" in prompt
    assert "issue_matches" in prompt
    assert "原始触发条件" in prompt
    assert "所有受影响路径" in prompt
    assert "严禁声称执行过测试或运行时验证" in prompt
    assert "绝不隐式标为 `resolved`" in prompt
    assert "Agent 判定哪些候选为真正的新 Bug" in prompt
    assert "不另报新 Bug" in prompt
    assert "宁缺勿滥" in prompt
    assert "TOCTOU" in prompt
    assert "actual_behavior" in prompt
    assert "acceptance_criteria" in prompt
    assert "key_locations" in prompt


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
    assert "只调用一次终态命令" in prompt
    assert "不得另发通知" in prompt
    assert "邮件类输出" in normalized
    assert "**Blocker**" in prompt and "**Next action**" in prompt
    assert "Lumon Delivery Blocker: <story-run-id> (attempt <n>)" in prompt
    assert "twg jira workitem comment update" in prompt
    assert "twg jira workitem comment create" in prompt
    assert "Lumon Delivery: delivery-<Story-key>" in prompt
    assert "原生内嵌" in prompt or "原生媒体" in prompt
    assert "不得只贴附件链接" in prompt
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
    assert "不得额外加类型过滤" in rules
    assert "transition ID" in rules
    assert "回读验证" in rules
    assert "Mock 画面不得替代真实链路" in rules
    assert "若目标状态为 `null`，全程不改 Jira 状态" in rules
    assert "verification_target" in rules
    assert "中文繁简体" in rules
    assert "精确 Lumon 标记" in rules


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
    assert f"发布模式：{mode}" in prompt
    normalized = " ".join(prompt.split())
    assert '目标/基准分支："release"' in prompt
    assert "Technical Plan" in prompt
    assert "保留触发 Flag" in prompt
    assert "已保存的发布模式优先于旧说明" in prompt
    assert "不等待、不检查也不触发自动部署" in normalized
    assert "fast-forward" in prompt
    assert "--branch <verified-target-branch>" in prompt
    assert "lumon/delivery-<Story-key>" in prompt
    assert "codex/delivery-" not in prompt
    assert "不得重新搜索 Backlog" in normalized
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
