"""Render Agent's packaged Workspace prompt template."""

from __future__ import annotations

import re
from collections import defaultdict
from functools import lru_cache
from importlib.resources import files
from string import Template
from typing import Literal

from lumon.agents.agent.model import AgentChannelContext, Message, WorkspaceContext
from lumon.capabilities.model import CapabilityBrief
from lumon.errors import AgentConfigError
from lumon.flows.model import FlowBrief, FlowDefinition

_TEMPLATE_PACKAGE = "lumon.agents.agent.templates"
_PROMPT_TEMPLATE_NAME = "workspace_prompt.md"
_RESUME_TEMPLATE_NAME = "workspace_resume_prompt.md"
_BLOCKS_TEMPLATE_NAME = "workspace_blocks.md"
_REQUIRED_BLOCKS = (
    "repository_guidance",
    "resume_reminder",
    "flow_selection_rule",
    "feishu_clarification",
    "feishu_source_rules",
    "scheduled_flow_header",
)
_BLOCK_HEADER_RE = re.compile(r"^##\s+([a-z_]+)\s*\Z")
_FEISHU_SOURCE_MARKERS = (
    "<feishu-reference-context>",
    "<feishu-quoted-message>",
    "<feishu-card-context>",
    "<feishu-shared-context>",
)
_REPO_LINE_RE = re.compile(
    r"^(?P<name>[^\s(]+) \((?P<path>[^,]+), branch (?P<branch>[^)]+)\); "
    r"MCP: (?P<mcp>[^;]+); remote: (?P<org>[^/\s]+)/(?P<remote_repo>[^\s]+)\Z"
)


@lru_cache(maxsize=1)
def _load_blocks() -> dict[str, str]:
    return parse_prompt_blocks(_load_template(_BLOCKS_TEMPLATE_NAME))


def parse_prompt_blocks(source: str) -> dict[str, str]:
    """Parse named ``## <key>`` prompt blocks from a Markdown document."""

    sections: dict[str, list[str]] = {}
    current_key: str | None = None
    for line in source.splitlines():
        match = _BLOCK_HEADER_RE.fullmatch(line)
        if match is not None:
            key = match.group(1)
            current_key = key
            sections.setdefault(key, [])
            continue
        if current_key is not None:
            sections[current_key].append(line)
    parsed = {key: "\n".join(lines).strip() for key, lines in sections.items()}
    missing = [key for key in _REQUIRED_BLOCKS if not parsed.get(key)]
    if missing:
        raise AgentConfigError(
            f"Packaged prompt blocks missing required sections: {', '.join(missing)}"
        )
    return parsed


def _block(key: str) -> str:
    return _load_blocks()[key]


def feishu_source_rules_text() -> str:
    """Return compact Feishu/email source rules for turns carrying reference evidence."""

    return _block("feishu_source_rules")


def has_feishu_source_markers(text: str) -> bool:
    """Return whether message text already carries quoted/card/reference evidence."""

    return any(marker in text for marker in _FEISHU_SOURCE_MARKERS)


def render_feishu_source(
    tag: Literal["feishu-quoted-message", "feishu-shared-context"], text: str
) -> str:
    """Wrap a preview without letting it close the prompt's source boundaries."""

    preview = text.replace("<", "&lt;")
    return f"<{tag}>\n{preview}\n</{tag}>"


def _render_feishu_source_rules(user_message: str, include_source_rules: bool | None) -> str:
    if include_source_rules is None:
        include_source_rules = has_feishu_source_markers(user_message)
    return f"{_block('feishu_source_rules')}\n\n" if include_source_rules else ""


def _render_feishu_clarification(channel_context: AgentChannelContext | None) -> str:
    return f"{_block('feishu_clarification')}\n\n" if channel_context else ""


class PromptRenderer:
    """Render one complete Agent prompt from packaged Markdown templates.

    The renderer owns the textual representation of Agent's prompt. Callers
    provide typed Workspace data, conversation history, and the selected SOUL;
    they do not need to know the template syntax or resource location.
    """

    def __init__(
        self, template_text: str | None = None, resume_template_text: str | None = None
    ) -> None:
        """Create a renderer using the packaged templates or supplied text."""

        source = template_text if template_text is not None else _load_template()
        if not source.strip():
            raise AgentConfigError("Packaged Agent Workspace prompt is empty.")
        self._template = Template(source)
        resume_source = (
            resume_template_text
            if resume_template_text is not None
            else _load_template(_RESUME_TEMPLATE_NAME)
        )
        if not resume_source.strip():
            raise AgentConfigError("Packaged Agent resume prompt is empty.")
        self._resume_template = Template(resume_source.rstrip("\n"))

    def render(
        self,
        *,
        context: WorkspaceContext,
        history: tuple[Message, ...],
        soul: str,
        user_message: str,
        channel_context: AgentChannelContext | None = None,
        scheduled_flow: FlowDefinition | None = None,
        include_source_rules: bool | None = None,
    ) -> str:
        """Render a self-contained prompt for one Workspace request."""

        return self._template.substitute(
            soul=soul.strip(),
            workspace_name=context.name,
            workspace_id=context.workspace_id,
            workspace_root=context.path,
            agents_path=context.agents_path,
            manifest_path=context.manifest_path,
            workspace_config_path=context.workspace_config_path,
            jira_line=f"jira: {context.jira_target}\n" if context.jira_target else "",
            repository_text=_render_repositories(context.repositories),
            repository_guidance=_block("repository_guidance"),
            available_flows=_render_available_flows(
                context.flow_briefs, allow_selection=scheduled_flow is None
            ),
            scheduled_flow_block=_render_scheduled_flow(scheduled_flow),
            available_capabilities=_render_available_capabilities(context.capability_briefs),
            agents_text=context.agents_text,
            history_block=_render_history(history),
            channel_context_text=_render_channel_context(channel_context),
            feishu_clarification=_render_feishu_clarification(channel_context),
            feishu_source_rules=_render_feishu_source_rules(user_message, include_source_rules),
            user_message=user_message,
        )

    def render_resume(
        self,
        *,
        user_message: str,
        channel_context: AgentChannelContext | None = None,
        visual_environment: str = "(not checked)",
        include_repository_guidance: bool = True,
        repositories: tuple[str, ...] | None = None,
        repositories_unchanged: bool = False,
        include_source_rules: bool | None = None,
        capability_briefs: tuple[CapabilityBrief, ...] = (),
        flow_briefs: tuple[FlowBrief, ...] = (),
    ) -> str:
        """Render compact context for a resumed or steered Codex turn."""

        del visual_environment  # Older callers can still pass this argument.
        repository_section = ""
        if repositories_unchanged:
            repository_section = (
                "<workspace-sync>\n"
                "repositories: unchanged (see lumon/workspace.toml)\n"
                "</workspace-sync>\n\n"
            )
        elif include_repository_guidance:
            repository_list = (
                f"当前已注册仓库：\n{_render_repositories(repositories)}\n\n"
                if repositories is not None
                else ""
            )
            repository_section = (
                repository_list
                + f"<repository-freshness>\n{_block('repository_guidance')}\n"
                + "</repository-freshness>\n\n"
            )

        return self._resume_template.substitute(
            resume_reminder=_block("resume_reminder"),
            repository_section=repository_section,
            available_flows=_render_available_flows(flow_briefs),
            available_capabilities=_render_available_capabilities(capability_briefs),
            channel_context_text=_render_channel_context(channel_context),
            feishu_clarification=_render_feishu_clarification(channel_context),
            feishu_source_rules=_render_feishu_source_rules(user_message, include_source_rules),
            user_message=user_message,
        )


def render_automation_prompt(
    template_name: Literal[
        "auto_test.md",
        "auto_test_clarification.md",
        "auto_scan.md",
        "auto_delivery.md",
        "auto_delivery_resume.md",
    ],
    **variables: str,
) -> str:
    """Render built-in automation rules separately from Workspace hook configuration."""

    source = _load_template(template_name)
    if not source.strip():
        raise AgentConfigError(f"Packaged automation workflow is empty: {template_name}")
    try:
        return Template(source).substitute(variables)
    except (KeyError, ValueError) as exc:
        raise AgentConfigError(f"Packaged automation workflow is invalid: {template_name}") from exc


def _load_template(template_name: str = _PROMPT_TEMPLATE_NAME) -> str:
    try:
        return files(_TEMPLATE_PACKAGE).joinpath(template_name).read_text(encoding="utf-8")
    except (ModuleNotFoundError, OSError, UnicodeDecodeError) as exc:
        raise AgentConfigError(f"Packaged Agent prompt is unavailable: {template_name}") from exc


def _render_repositories(repositories: tuple[str, ...]) -> str:
    if not repositories:
        return "(暂无已注册仓库)"
    grouped: dict[tuple[str, str], dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    unmatched: list[str] = []
    parsed: list[tuple[str, str, str, str]] = []
    for item in repositories:
        match = _REPO_LINE_RE.fullmatch(item)
        if (
            match is not None
            and match.group("path") == f"repos/{match.group('name')}"
            and match.group("remote_repo") == match.group("name")
        ):
            parsed.append(
                (
                    match.group("name"),
                    match.group("branch"),
                    match.group("mcp"),
                    match.group("org"),
                )
            )
        else:
            unmatched.append(item)

    if len(parsed) < 2:
        return "\n".join(f"- {item}" for item in repositories)

    group_counts: dict[tuple[str, str], int] = defaultdict(int)
    for _name, _branch, mcp, org in parsed:
        group_counts[(mcp, org)] += 1

    lines: list[str] = []
    for name, branch, mcp, org in parsed:
        if group_counts[(mcp, org)] >= 2:
            grouped[(mcp, org)][branch].append(name)
        else:
            unmatched.append(
                f"{name} (repos/{name}, branch {branch}); MCP: {mcp}; remote: {org}/{name}"
            )

    for (mcp, org), branches in grouped.items():
        lines.append(f"(path: repos/<name>; shared MCP: {mcp}; org: {org})")
        for branch, names in branches.items():
            lines.append(f"- branch {branch}: {', '.join(names)}")
    for item in unmatched:
        lines.append(f"- {item}")
    return "\n".join(lines)


def _render_history(history: tuple[Message, ...]) -> str:
    if not history:
        return ""
    lines = ["<conversation-history>"]
    for item in history:
        speaker = "user" if item.direction == "inbound" else "agent"
        lines.append(f"[{speaker}] {item.text}")
    return "\n".join([*lines, "</conversation-history>", "", ""])


def _render_channel_context(channel_context: AgentChannelContext | None) -> str:
    if channel_context is None:
        return "(当前无飞书消息上下文，禁止猜测聊天或消息目标)"
    values = (
        ("channel", channel_context.channel),
        ("chat_type", channel_context.chat_type),
        ("chat_id", channel_context.chat_id),
        ("source_message_id", channel_context.source_message_id),
        ("thread_id", channel_context.thread_id),
        ("root_id", channel_context.root_id),
        ("delivery_mode", channel_context.delivery_mode),
        ("identity", channel_context.identity),
    )
    return " | ".join(f"{key}: {_prompt_value(value)}" for key, value in values)


def _prompt_value(value: str | None) -> str:
    return (value or "(none)").replace("\r", " ").replace("\n", " ").strip()


def _render_available_flows(
    flow_briefs: tuple[FlowBrief, ...], *, allow_selection: bool = True
) -> str:
    if not flow_briefs:
        return ""
    lines = ["<available-flows>"]
    if allow_selection:
        lines.append(_block("flow_selection_rule"))
    for flow in flow_briefs:
        lines.append(f"- id: {flow.flow_id}; brief: {flow.brief}; full detail: {flow.path}")
    return "\n".join([*lines, "</available-flows>", "", ""])


def _render_scheduled_flow(flow: FlowDefinition | None) -> str:
    if flow is None:
        return ""
    return (
        "<scheduled-flow>\n"
        f"{_block('scheduled_flow_header')}\n"
        f"Selected Flow ID: {flow.flow_id}\n\n{flow.content}\n"
        "</scheduled-flow>\n\n"
    )


def _render_available_capabilities(capability_briefs: tuple[CapabilityBrief, ...]) -> str:
    lines = ["<available-capabilities>"]
    if not capability_briefs:
        lines.append("(当前无已启用的 Workspace Capability)")
    for capability in capability_briefs:
        lines.append(
            f"- id: {capability.capability_id}; brief: {capability.brief}; "
            f"full detail: {capability.path}"
        )
    return "\n".join([*lines, "</available-capabilities>", "", ""])
