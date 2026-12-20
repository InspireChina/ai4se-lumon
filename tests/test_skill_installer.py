"""Contract tests for global Skill installation."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import pytest

from lumon.errors import SkillInstallError
from lumon.skills.catalog import SkillCatalog
from lumon.skills.installer import SkillInstaller


def test_preview_is_read_only(skills_root: Path) -> None:
    installer = SkillInstaller(skills_root=skills_root)

    preview = installer.preview()

    assert [(item.name, item.action) for item in preview] == [
        ("lumon-story-planning", "will_install"),
        ("lumon-technical-planning", "will_install"),
    ]
    assert not skills_root.exists()


def test_catalog_contains_chinese_dual_mode_planning_skills() -> None:
    catalog = SkillCatalog()

    assert catalog.names() == ("lumon-story-planning", "lumon-technical-planning")
    with pytest.raises(KeyError):
        catalog.source("lumon-workspace")

    for name in catalog.names():
        content = catalog.source(name).joinpath("SKILL.md").read_text(encoding="utf-8")
        assert "twg jira workitem get" in content
        assert "独立项目模式" in content
        assert "AGENTS.md" in content


def test_story_skill_can_finish_in_chat_without_a_tracker_or_repository(skills_root: Path) -> None:
    SkillInstaller(skills_root=skills_root).install()
    story = (skills_root / "lumon-story-planning" / "SKILL.md").read_text(encoding="utf-8")
    assert "没有仓库或项目文件也可起草" in story
    assert "不调用 TWG，不要求登录" in story
    assert "省略 Jira 字段和占位符，只请求确认内容" in story
    assert "在会话中交付完整定稿" in story
    assert "确认内容不授权写文件、建单或开始开发" in story
    assert "完整 Markdown 正文，保留未改章节" in story


def test_story_skill_targets_the_verified_active_sprint_for_jira(skills_root: Path) -> None:
    SkillInstaller(skills_root=skills_root).install()
    story = (skills_root / "lumon-story-planning" / "SKILL.md").read_text(encoding="utf-8")
    assert "twg jira board sprints query" in story and "--state active" in story
    assert "多个候选时请用户选择" in story and "不得退回 Backlog" in story
    assert "create-metadata" in story and "--fields-json" in story
    assert "customfield_" not in story
    assert "核对项目、类型、Sprint ID 和 active 状态" in story
    assert "不重复创建" in story and "保留原 Sprint" in story
    assert "仅限已核实不使用 Sprint 的 Kanban 项目" in story
    assert "用户明确批准无 Sprint 建单" in story
    assert "创建时省略 Sprint 字段" in story
    assert "没有活跃 Sprint 或查询失败均不得改走 Kanban 路径" in story


def test_installed_planning_skills_share_acceptance_ids(skills_root: Path) -> None:
    SkillInstaller(skills_root=skills_root).install()
    story = (skills_root / "lumon-story-planning" / "SKILL.md").read_text(encoding="utf-8")
    plan = (skills_root / "lumon-technical-planning" / "SKILL.md").read_text(encoding="utf-8")
    assert "唯一且连续的编号" in story
    assert "沿用已确认 Story 的无 Jira 选择" in plan
    assert "逐条沿用 Story 的验收编号" in plan
    assert "| AC | Verification Method | Expected Observable Result |" in plan
    for criterion in ("AC1", "AC2"):
        assert f"**{criterion}**" in story
        assert f"| `{criterion}` |" in plan


def test_existing_skill_directory_is_skipped_without_overwrite(skills_root: Path) -> None:
    existing = skills_root / "lumon-story-planning"
    existing.mkdir(parents=True)
    skill_file = existing / "SKILL.md"
    skill_file.write_text("keep this file\n", encoding="utf-8")

    result = SkillInstaller(skills_root=skills_root).install()

    assert result.installed == ("lumon-technical-planning",)
    assert result.skipped_existing == ("lumon-story-planning",)
    assert skill_file.read_text(encoding="utf-8") == "keep this file\n"


def test_new_skill_install_can_be_rolled_back(skills_root: Path) -> None:
    installer = SkillInstaller(skills_root=skills_root)

    result = installer.install()
    assert (skills_root / "lumon-story-planning").is_dir()
    assert (skills_root / "lumon-technical-planning").is_dir()

    result.rollback()

    assert not skills_root.exists()


class FailingCatalog(SkillCatalog):
    """Expose one valid Skill and one broken bundle for rollback tests."""

    def names(self) -> tuple[str, ...]:
        return ("lumon-story-planning", "missing-bundle")

    def source(self, name: str):
        if name == "lumon-story-planning":
            return resources.files("lumon.bundled_skills").joinpath("lumon-story-planning")
        raise KeyError(name)


def test_failed_bundle_install_removes_all_new_global_content(skills_root: Path) -> None:
    installer = SkillInstaller(skills_root=skills_root, catalog=FailingCatalog())

    with pytest.raises(SkillInstallError, match="missing-bundle"):
        installer.install()

    assert not skills_root.exists()
