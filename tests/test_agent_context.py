"""Tests for Agent Workspace selection and prompt assembly."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest

from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.model import InboundMessage, Message
from lumon.agents.agent.prompt import PromptRenderer
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import AgentRuntimeError, WorkspaceNotFoundError
from lumon.flows.catalog import FlowCatalog
from lumon.skills.installer import SkillInstaller
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.model import InitRequest
from lumon.workspace.registry import WorkspaceRegistry

_REMINDER = (
    "若在长对话中遗忘工作区规则，请重新读取 AGENTS.md；"
    "使用 Flow 或 Capability 前先读对应完整 Markdown。"
)
_FLOW_MARKER = '<lumon-flow>{"flow_id":"<id>","status":"selected"}</lumon-flow>'


def _workspace(tmp_path: Path, state_root: Path, name: str) -> Path:
    target = tmp_path / name
    WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / f"skills-{name}"),
        registry=WorkspaceRegistry(state_root),
    ).initialize(InitRequest(target, name=name))
    return target


def _config(workspace_id: UUID | None = None) -> AgentConfig:
    return AgentConfig(
        enabled=True,
        default_workspace_id=workspace_id,
        feishu_app_id="cli_test",
        feishu_app_secret="secret-value",
    )


def _flow_content(brief: str = "Generate test cases.") -> str:
    return (
        "---\n"
        'id = "test-case-generation"\n'
        'name = "Test case generation"\n'
        "enabled = true\n"
        f'brief = "{brief}"\n'
        "---\n\n"
        "# Test case generation\n\n"
        "Follow the Workspace flow.\n"
    )


def _capability_content(brief: str = "Inspect AWS resources.") -> str:
    return (
        "---\n"
        'id = "aws-cli"\n'
        'name = "AWS CLI"\n'
        "enabled = true\n"
        f'brief = "{brief}"\n'
        "---\n\n"
        "# AWS CLI\n\n"
        "Use the local AWS CLI guidance.\n"
    )


def test_unique_workspace_is_resolved_and_prompt_contains_local_rules(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    target = _workspace(tmp_path, state_root, "review-lab")
    flow_path = target / "lumon" / "flows" / "test-case-generation.md"
    flow_path.write_text(_flow_content(), encoding="utf-8")
    capability_path = target / "lumon" / "capabilities" / "aws-cli.md"
    capability_path.write_text(_capability_content(), encoding="utf-8")
    registration = WorkspaceRegistry(state_root).list()[0]
    builder = WorkspaceContextBuilder(_config(), WorkspaceRegistry(state_root))

    context = builder.resolve_workspace()
    prompt = builder.build_prompt(
        context,
        (
            Message(
                conversation_key="chat",
                direction="inbound",
                text="<feishu-card-context>What is here?</feishu-card-context>",
                created_at="now",
            ),
        ),
        "Inspect the README",
        channel_context=InboundMessage(
            event_id="event-1",
            message_id="om-source",
            chat_id="oc-current",
            chat_type="group",
            text="Inspect the README",
            sender_id="ou-user",
            sender_type="user",
            thread_id="omt-current",
            root_id="om-root",
        ).channel_context,
    )

    assert context.path == target.resolve()
    assert context.workspace_id == registration.workspace_id
    assert "Inspect the README" in prompt
    assert "AGENTS.md" in prompt
    assert prompt.count("禁止读取、复制或泄露凭证") == 1
    assert "<agent-soul>" not in prompt
    assert "<capability-routing>" not in prompt
    assert "<lumon-webhook>" not in prompt
    assert "lumon webhook send" in prompt
    assert "<lumon-progress>" in prompt
    assert "Scope `search_code` to `repo:owner/name`." in prompt
    assert "--task <task-key> --mode read|work --json" in prompt
    assert "--history-days" not in prompt and "history_covered" not in prompt
    assert (
        "<conversation-history>\n"
        "[user] <feishu-card-context>What is here?</feishu-card-context>\n"
        "</conversation-history>" in prompt
    )
    assert context.flow_briefs[0].flow_id == "test-case-generation"
    assert "<available-flows>\nSelect at most one Flow by intent" in prompt
    assert _FLOW_MARKER in prompt
    assert "<flow-routing>" not in prompt
    assert "id: test-case-generation; brief:" in prompt
    assert "full detail: lumon/flows/test-case-generation.md" in prompt
    assert context.capability_briefs[0].capability_id == "aws-cli"
    assert "<available-capabilities>" in prompt
    assert "id: aws-cli; brief: Inspect AWS resources." in prompt
    assert "full detail: lumon/capabilities/aws-cli.md" in prompt
    assert "<lumon-channel-context>" in prompt
    assert "`lark-cli mail +thread`" not in prompt
    assert "<scheduled-flow>" not in prompt
    assert "chat_id: oc-current" in prompt
    assert "source_message_id: om-source" in prompt
    assert "delivery_mode: group_thread" in prompt
    assert "Use the local AWS CLI guidance." not in prompt
    assert "match hints:" not in prompt
    assert "Treat acceptance criteria as the primary authority" not in prompt


def test_automation_context_uses_the_configured_repository_scope(tmp_path: Path) -> None:
    from lumon.workspace.config import WorkspaceConfig
    from lumon.workspace.model import RepositoryRecord

    state_root = tmp_path / "state"
    target = _workspace(tmp_path, state_root, "scope")
    registration = WorkspaceRegistry(state_root).list()[0]
    WorkspaceConfig(
        "scope",
        (
            RepositoryRecord(
                "scan", "https://example.test/scan", "repos/scan", "main", auto_delivery=False
            ),
            RepositoryRecord(
                "delivery",
                "https://example.test/delivery",
                "repos/delivery",
                "main",
                auto_scan=False,
            ),
        ),
    ).write(target / "lumon" / "workspace.toml")
    builder = WorkspaceContextBuilder(
        _config(registration.workspace_id), WorkspaceRegistry(state_root)
    )
    assert len(builder.resolve_workspace().repositories) == 2
    assert builder.resolve_workspace(automation="scan").repositories[0].startswith("scan ")
    assert builder.resolve_workspace(automation="delivery").repositories[0].startswith("delivery ")


def test_resumed_and_steered_prompts_include_current_capabilities(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    workspace = _workspace(tmp_path, state_root, "flow-refresh-lab")
    FlowCatalog(workspace).create(_flow_content())
    CapabilityCatalog(workspace).create(_capability_content())
    builder = WorkspaceContextBuilder(_config(), WorkspaceRegistry(state_root))
    context = builder.resolve_workspace()

    prompt = builder.build_resume_prompt(
        "generate test cases",
        capability_briefs=context.capability_briefs,
        flow_briefs=context.flow_briefs,
        repositories_unchanged=True,
    )
    steering = builder.build_resume_prompt(
        "先不要 push",
        capability_briefs=context.capability_briefs,
        include_repository_guidance=False,
    )

    for text in (prompt, steering):
        assert _REMINDER in text
        assert "<pinned-rules>" not in text
        assert "<lumon-channel-context>" in text
        assert "<available-capabilities>\n- id: aws-cli; brief: Inspect AWS resources." in text
        assert "Use the local AWS CLI guidance." not in text
        assert "`lark-cli mail +thread`" not in text
    assert "<available-flows>\nSelect at most one Flow by intent" in prompt
    assert _FLOW_MARKER in prompt
    assert "full detail: lumon/flows/test-case-generation.md" in prompt
    sync_block = (
        "<workspace-sync>\nrepositories: unchanged (see lumon/workspace.toml)\n</workspace-sync>"
    )
    assert sync_block in prompt
    assert "<repository-freshness>" not in prompt
    assert "<user-message>\ngenerate test cases\n</user-message>" in prompt
    assert "<available-flows>" not in steering
    assert "<workspace-sync>" not in steering
    assert "<repository-freshness>" not in steering
    assert "先不要 push" in steering


def test_resume_prompt_refreshes_the_repository_list() -> None:
    renderer = PromptRenderer()
    prompt = renderer.render_resume(user_message="check", repositories=("app (branch main)",))
    assert "Current registered repositories:\n- app (branch main)" in prompt
    assert "lumon workspace prepare-repository" in prompt
    steering = renderer.render_resume(
        user_message="stop",
        include_repository_guidance=False,
        repositories=("app",),
        visual_environment="old environment snapshot",
    )
    assert "Current registered repositories" not in steering
    assert "old environment snapshot" not in steering


def test_channel_context_uses_direct_delivery_for_private_messages() -> None:
    message = InboundMessage(
        event_id="event-1",
        message_id="om-private",
        chat_id="oc-private",
        chat_type="p2p",
        text="send the file",
        sender_id="ou-user",
        sender_type="user",
    )

    context = message.channel_context

    assert context.chat_id == "oc-private"
    assert context.source_message_id == "om-private"
    assert context.delivery_mode == "private_direct"


def test_explicit_missing_workspace_does_not_fallback(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    _workspace(tmp_path, state_root, "available")
    builder = WorkspaceContextBuilder(_config(uuid4()), WorkspaceRegistry(state_root))

    with pytest.raises(WorkspaceNotFoundError, match="not registered"):
        builder.resolve_workspace()


def test_multiple_workspaces_require_explicit_default(tmp_path: Path) -> None:
    state_root = tmp_path / "state"
    _workspace(tmp_path, state_root, "first")
    _workspace(tmp_path, state_root, "second")
    builder = WorkspaceContextBuilder(_config(), WorkspaceRegistry(state_root))

    with pytest.raises(AgentRuntimeError, match="multiple Workspaces"):
        builder.resolve_workspace()


def test_prompt_renderer_can_use_a_local_template_without_changing_context_resolution(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    _workspace(tmp_path, state_root, "template-lab")
    builder = WorkspaceContextBuilder(
        _config(),
        WorkspaceRegistry(state_root),
        prompt_renderer=PromptRenderer("workspace=${workspace_name}\nmessage=${user_message}\n"),
    )

    prompt = builder.build_prompt(builder.resolve_workspace(), (), "Inspect the template")

    assert prompt == "workspace=template-lab\nmessage=Inspect the template\n"


def test_scheduled_flow_prompt_contains_only_the_explicitly_selected_flow(
    tmp_path: Path,
) -> None:
    state_root = tmp_path / "state"
    target = _workspace(tmp_path, state_root, "scheduled-flow-lab")
    selected = FlowCatalog(target).create(_flow_content())
    other = FlowCatalog(target).create(
        _flow_content().replace("test-case-generation", "other-flow")
    )
    builder = WorkspaceContextBuilder(_config(), WorkspaceRegistry(state_root))

    prompt = builder.build_prompt(
        builder.resolve_workspace(),
        (),
        f"Run the scheduled Workspace Flow '{selected.flow_id}' now.",
        scheduled_flow=selected,
    )

    scheduled = prompt.split("<scheduled-flow>\n")[1].split("\n</scheduled-flow>")[0]
    assert f"Selected Flow ID: {selected.flow_id}" in scheduled
    assert "request_user_input_async" not in prompt
    assert selected.content in scheduled
    assert "Run the selected Flow only." in scheduled
    assert f"Selected Flow ID: {other.flow_id}" not in prompt
    assert _FLOW_MARKER not in prompt
    assert "Select at most one Flow by intent" not in prompt


def test_source_rules_and_grouped_repositories_render_only_when_needed(tmp_path: Path) -> None:
    from lumon.workspace.config import WorkspaceConfig
    from lumon.workspace.model import RepositoryRecord

    state_root = tmp_path / "state"
    target = _workspace(tmp_path, state_root, "grouped-lab")
    registration = WorkspaceRegistry(state_root).list()[0]
    WorkspaceConfig(
        "grouped-lab",
        (
            RepositoryRecord(
                "alpha",
                "https://github.com/org/alpha.git",
                "repos/alpha",
                "master",
                mcp_server="lumon_github_1234567890ab",
            ),
            RepositoryRecord(
                "beta",
                "https://github.com/org/beta.git",
                "repos/beta",
                "main",
                mcp_server="lumon_github_1234567890ab",
            ),
        ),
    ).write(target / "lumon" / "workspace.toml")
    builder = WorkspaceContextBuilder(
        _config(registration.workspace_id), WorkspaceRegistry(state_root)
    )
    channel_context = InboundMessage(
        event_id="event-2",
        message_id="om-2",
        chat_id="oc-2",
        chat_type="p2p",
        text="<feishu-quoted-message>\nThread\n</feishu-quoted-message>\n\ncheck",
        sender_id="ou-user",
        sender_type="user",
    ).channel_context

    initial = builder.build_prompt(
        builder.resolve_workspace(),
        (),
        "<feishu-quoted-message>\nThread\n</feishu-quoted-message>\n\ncheck",
        channel_context=channel_context,
    )
    assert "(path: repos/<name>; shared MCP: lumon_github_1234567890ab; org: org)" in initial
    assert "- branch master: alpha" in initial
    assert "- branch main: beta" in initial
    assert "`lark-cli mail +thread`" in initial
    assert "`lark-cli docs +fetch`" in initial
    assert "<conversation-history>" not in initial
    assert "<available-flows>" not in initial

    unchanged_resume = builder.build_resume_prompt(
        "follow up",
        channel_context=channel_context,
        include_repository_guidance=False,
        repositories_unchanged=True,
    )
    for prompt in (initial, unchanged_resume):
        assert "不要调用 request_user_input_async" in prompt
        assert "本轮最终 Markdown" in prompt
        assert "未回答不代表同意" in prompt
        assert "不授权写入 Jira" in prompt
    assert "<workspace-sync>" in unchanged_resume
    assert "repositories: unchanged" in unchanged_resume
    assert "<repository-freshness>" not in unchanged_resume
    assert "`lark-cli mail +thread`" not in unchanged_resume


def test_planning_skills_are_interactive_and_respect_workspace_choices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lumon.skills.settings import WorkspaceSkillSettings
    from lumon.workspace.settings import JiraSettings, WorkspaceSettingsStore

    monkeypatch.setenv("HOME", str(tmp_path))
    state_root = tmp_path / "state"
    target = _workspace(tmp_path, state_root, "planning")
    builder = WorkspaceContextBuilder(_config(), WorkspaceRegistry(state_root))
    assert not builder.resolve_workspace(interactive=True).flow_briefs
    installer = SkillInstaller()
    installer.install()
    context = builder.resolve_workspace(interactive=True)
    assert {item.flow_id for item in context.flow_briefs} == {
        "lumon-story-planning",
        "lumon-technical-planning",
    }
    assert not builder.resolve_workspace(automation="delivery").flow_briefs
    assert not builder.resolve_workspace().flow_briefs
    prompt = builder.build_prompt(context, (), "Create a story")
    for request in (
        prompt,
        builder.build_resume_prompt("Approve the story", flow_briefs=context.flow_briefs),
    ):
        assert "No default Jira target" in request
        assert "确认后在会话中返回完整定稿" in request
        assert "仅在用户要求发布时才确认写入目标" in request
        assert "活跃 Sprint" not in request and "Backlog" not in request
    assert "SKILL.md" in prompt and "Repository Mapping" in prompt
    assert "最新完整 Markdown" in prompt and "重新等待用户明确批准" in prompt
    assert "## 基于 Code Base" not in prompt
    assert "lumon/flows/lumon-story-planning.md" in prompt
    assert "lumon/flows/lumon-technical-planning.md" in prompt

    store = WorkspaceSettingsStore(state_root)
    store.save(store.load(context.workspace_id).with_jira(JiraSettings("qa.atlassian.net", "QA")))
    context = builder.resolve_workspace(interactive=True)
    for request in (
        builder.build_prompt(context, (), "Create a story"),
        builder.build_resume_prompt("I approve the draft", flow_briefs=context.flow_briefs),
    ):
        assert "qa.atlassian.net / QA" in request
        assert "不用 Jira 时优先于工作区默认设置" in request
        assert "后续改稿沿用此选择" in request
        assert "多个活跃 Sprint 时请用户选择" in request
        assert "无法核实目标时不建单" in request
        assert "不得退回 Backlog" in request
        assert "用户明确批准后再查重并复核 Sprint" in request
        assert "回读核对活跃 Sprint ID" in request
        assert "更新已有 Story 时保留原 Sprint" in request
        assert "无活跃 Sprint 或查询失败时停止" in request
        assert "仅限已核实不使用 Sprint 的 Kanban 项目" in request
        assert "用户明确批准无 Sprint 建单" in request
    skill = installer.skills_root / "lumon-story-planning" / "SKILL.md"
    WorkspaceSkillSettings(state_root).set_enabled(context.workspace_id, str(skill), False)
    context = builder.resolve_workspace(interactive=True)
    resumed = builder.build_resume_prompt("Revise the plan", flow_briefs=context.flow_briefs)
    assert "lumon-story-planning" not in resumed
    assert "Story 默认只确认内容" not in resumed
    assert "活跃 Sprint" not in resumed
    assert "lumon-technical-planning" in resumed
    assert "qa.atlassian.net / QA" in resumed
    for request in (prompt, resumed):
        assert "在飞书消息中直接" in request
        assert "<lumon-draft>" not in request

    custom = FlowCatalog(target).save(
        _flow_content().replace("test-case-generation", "lumon-technical-planning")
    )
    context = builder.resolve_workspace(interactive=True)
    assert context.flow_briefs == (custom.flow_brief,)
    assert "在飞书消息中直接" not in builder.build_prompt(context, (), "hello")
    FlowCatalog(target).save(custom.content.replace("enabled = true", "enabled = false"))
    assert not builder.resolve_workspace(interactive=True).flow_briefs
