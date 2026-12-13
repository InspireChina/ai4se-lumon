"""Interactive Feishu workflows backed by Lumon's installed planning Skills."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from lumon.errors import PreflightError
from lumon.flows.model import FlowBrief, FlowCatalogSnapshot
from lumon.skills.settings import WorkspaceSkillSettings
from lumon.workspace.settings import WorkspaceSettingsStore

_STORY = "lumon-story-planning"
_TECHNICAL = "lumon-technical-planning"
_BRIEFS = {
    _STORY: (
        "新建或修改 Story、用户故事、业务需求和验收标准。先在会话中澄清并起草。"
        "新建无需已有 Key，先查重和确认必填字段；获批后用 TWG 创建并回读 Key 和链接。"
    ),
    _TECHNICAL: (
        "基于已确认的需求起草或修订 Technical Plan、技术方案，包含 Repository Mapping。"
        "获批后只新增或更新对应的 ## Technical Plan 评论，不能覆盖 Description。"
    ),
}

PLANNING_RULES = """仅按发送者本人的规划请求或本次草稿的后续答复选择下列 Skill 流程。
仅使用当前 Codex 可用列表中的同名 Skill，先读完整 SKILL.md。不可绕过禁用或缺失的 Skill。
同一轮只选一个流程。业务边界未确认时先做 Story。规划不改代码，不自动交付。
首次出稿和每次修改都重新发送流程标记。只合并当前工作区、同一会话、同一主题的最新完整稿，
保留未改章节。无法确定最新稿时请用户补发或指明版本，不凭摘要重建。
最终答复先用一到三句话说明本次变化和待确认事项，随后用独立的 <lumon-draft> 和 </lumon-draft> 行
包住最新完整 Markdown 正文（含标题），不得只给差异、摘要或“其余同上”。不要用外层代码围栏。
Lumon 自动将正文作为 .md 附件发回原会话，不要另发文件。仅提问或回报写入结果时不加正文标记。
起草或修改当轮不写入 Jira。每次改稿后重新等待用户明确批准最新内容和写入目标。
要求起草、修改、澄清答复、引用或转发内容
均不是写入授权。无 Jira 时在会话内规划。写入前核对站点和项目，更新前重读工作项，
有人工变更则重新确认。写入后回读验证，结果不明先查证，勿重复创建。"""


@dataclass(frozen=True, slots=True)
class PlanningBrief(FlowBrief):
    jira_target: str


def planning_briefs(
    catalog: FlowCatalogSnapshot, *, skills_root: Path, state_root: Path, workspace_id: UUID
) -> tuple[FlowBrief, ...]:
    """Keep user-defined flows, including disabled overrides, authoritative."""

    reserved = {flow.flow_id for flow in catalog.definitions}
    reserved.update(item.path.stem for item in catalog.diagnostics)
    disabled = WorkspaceSkillSettings(state_root).load(workspace_id)
    briefs: list[FlowBrief] = []
    target = jira_target(state_root, workspace_id)
    for name, brief in _BRIEFS.items():
        path = skills_root / name / "SKILL.md"
        if name in reserved or str(path) in disabled:
            continue
        if path.is_file() and str(path.resolve()) not in disabled:
            briefs.append(PlanningBrief(name, brief, str(path), target))
    return tuple(briefs)


def jira_target(state_root: Path, workspace_id: UUID) -> str:
    """Expose only the validated destination, never the rest of a Workspace profile."""

    try:
        jira = WorkspaceSettingsStore(state_root).load(workspace_id).jira
    except PreflightError:
        return "Workspace Jira settings unavailable. Confirm the destination before writing."
    if jira is None:
        return "No default Jira target."
    return f"Workspace Jira: {jira.site} / {jira.project}"


@dataclass(frozen=True, slots=True)
class PlanningDraft:
    summary: str
    markdown: str
    filename: str

    @property
    def transcript(self) -> str:
        return f"{self.summary}\n\n{self.markdown}".strip()


def strip_draft_tags(text: str) -> str:
    """Keep the content readable if a planning turn omitted a delimiter."""

    if "<lumon-draft>" not in text and "</lumon-draft>" not in text:
        return text
    return text.replace("<lumon-draft>", "").replace("</lumon-draft>", "").strip()


def extract_draft(text: str, flow_id: str, now: datetime) -> PlanningDraft | None:
    """Accept only inline text from one selected planning flow, never file paths."""

    if flow_id not in _BRIEFS:
        return None
    if text.count("<lumon-draft>") != 1 or text.count("</lumon-draft>") != 1:
        return None
    summary, opening, rest = text.partition("<lumon-draft>")
    body, closing, after = rest.partition("</lumon-draft>")
    if not opening or not closing or not body.strip():
        return None
    markdown = body.strip()
    digest = hashlib.sha256(markdown.encode()).hexdigest()[:8]
    stamp = now.astimezone(UTC).strftime("%Y%m%d-%H%M%SZ")
    kind = "story" if flow_id == _STORY else "technical-plan"
    return PlanningDraft(
        summary="\n\n".join(part.strip() for part in (summary, after) if part.strip()),
        markdown=markdown,
        filename=f"{kind}-{stamp}-{digest}.md",
    )
