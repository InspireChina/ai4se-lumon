"""Interactive planning rules for Workspace workflows."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from lumon.errors import PreflightError
from lumon.flows.model import FlowBrief, FlowCatalogSnapshot
from lumon.flows.planning import available_skill
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.workspace.settings import WorkspaceSettingsStore

PLANNING_RULES = """仅按发送者本人的规划请求或本次草稿的后续答复选择下列规划流程。
先读选定流程的完整 Markdown，再读它引用的 Skill 的完整 SKILL.md。
仅使用当前 Codex 可用列表中的 Skill。不可绕过禁用或缺失的 Skill。
同一轮只选一个流程。业务边界未确认时先做 Story。规划不改代码，不自动交付。
首次出稿和每次修改都重新发送流程标记。只合并当前工作区、同一会话、同一主题的最新完整稿，
保留未改章节。无法确定最新稿时请用户补发或指明版本，不凭摘要重建。
首次出稿和每次修改时，先用一到三句话说明变化和待确认事项，空一行后在飞书消息中直接
写出最新完整 Markdown 正文（含标题）。用小标题和列表分段，保留未改章节，不得只给差异、
摘要或“其余同上”。不要用外层代码围栏、正文标记或附件。仅澄清问题或回报写入结果时简短回复。
起草或修改当轮不写入 Jira。每次改稿后重新等待用户明确批准最新内容。
仅在用户要求发布时才确认写入目标。写入须同时获批最新内容和目标。
要求起草、修改、澄清答复、引用或转发内容
均不是写入授权。无 Jira 时在会话内规划。写入前核对站点和项目，更新前重读工作项，
有人工变更则重新确认。写入后回读验证，结果不明先查证，勿重复创建。"""

# Existing workspaces can still have older, user-managed workflow and Skill files.
STORY_CHAT_RULES = """Story 默认只确认内容，确认后在会话中返回完整定稿，规划即完成。
用户指定不用 Jira 时优先于工作区默认设置，后续改稿沿用此选择，不调用 TWG 或询问发布目标。
只有用户要求发布到 Jira 时才执行流程和 Skill 的写入检查。"""

STORY_CREATION_RULES = """仅在新建 Jira Story 时，核实目标项目和看板。无法核实目标时不建单。
Scrum 项目随草稿列出当前活跃 Sprint。多个活跃 Sprint 时请用户选择。
无活跃 Sprint 或查询失败时停止，不得退回 Backlog。用户明确批准后再查重并复核 Sprint，
变更时重新确认。创建时设置 Sprint 字段，回读核对活跃 Sprint ID，返回 Key、链接和 Sprint 名称。
仅限已核实不使用 Sprint 的 Kanban 项目，经用户明确批准无 Sprint 建单后，复核目标、查重，
创建时省略 Sprint，回读确认。更新已有 Story 时保留原 Sprint。"""


@dataclass(frozen=True, slots=True)
class PlanningBrief(FlowBrief):
    jira_target: str | None
    skill_name: str


def planning_briefs(
    catalog: FlowCatalogSnapshot, *, skills_root: Path, state_root: Path, workspace_id: UUID
) -> tuple[FlowBrief, ...]:
    """Keep user-defined flows, including disabled overrides, authoritative."""

    disabled = WorkspaceSkillSettings(state_root).load(workspace_id)
    briefs: list[FlowBrief] = []
    target = jira_target(state_root, workspace_id)
    for flow in catalog.enabled:
        if flow.planning_skill and available_skill(
            skills_root / flow.planning_skill / "SKILL.md", disabled
        ):
            briefs.append(
                PlanningBrief(
                    flow.flow_id, flow.brief, flow.path.as_posix(), target, flow.planning_skill
                )
            )
    return tuple(briefs)


def jira_target(state_root: Path, workspace_id: UUID) -> str | None:
    """Expose only the validated destination, never the rest of a Workspace profile."""

    try:
        jira = WorkspaceSettingsStore(state_root).load(workspace_id).jira
    except PreflightError:
        return None
    if jira is None:
        return None
    return f"Workspace Jira: {jira.site} / {jira.project}"


def strip_draft_tags(text: str) -> str:
    """Hide legacy draft delimiters in conversations resumed from 2.7.2."""

    if "<lumon-draft>" not in text and "</lumon-draft>" not in text:
        return text
    return text.replace("<lumon-draft>", "").replace("</lumon-draft>", "").strip()
