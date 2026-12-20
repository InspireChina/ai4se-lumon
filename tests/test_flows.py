"""Contract tests for Workspace-scoped Markdown flows."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from lumon.errors import PreflightError
from lumon.flows.catalog import FlowCatalog, FlowValidationError
from lumon.flows.defaults import ensure_planning_workflows
from lumon.flows.protocol import extract_flow_selection
from lumon.workspace.layout import WorkspaceLayout


def _flow_content(
    flow_id: str = "custom-flow",
    *,
    enabled: bool = True,
    brief: str = "Handle a custom request.",
) -> str:
    enabled_value = "true" if enabled else "false"
    return (
        "---\n"
        f'id = "{flow_id}"\n'
        'name = "Custom flow"\n'
        f"enabled = {enabled_value}\n"
        f'brief = "{brief}"\n'
        "---\n\n"
        "# Custom flow\n\n"
        "Follow the custom request steps.\n"
    )


def test_flow_is_valid_and_briefs_do_not_include_the_body(tmp_path: Path) -> None:
    catalog = FlowCatalog(tmp_path)
    definition = catalog.create(_flow_content("test-case-generation", brief="Generate test cases."))

    snapshot = catalog.discover()

    assert definition.flow_id == "test-case-generation"
    assert definition.path == Path("lumon/flows/test-case-generation.md")
    assert snapshot.diagnostics == ()
    assert snapshot.briefs[0].flow_id == "test-case-generation"
    assert snapshot.briefs[0].path == "lumon/flows/test-case-generation.md"
    assert snapshot.briefs[0].brief == "Generate test cases."
    assert not hasattr(snapshot.briefs[0], "name")
    assert not hasattr(snapshot.briefs[0], "match_hints")
    assert "Follow the custom request steps." in definition.body


def test_catalog_exposes_disabled_flows_but_excludes_them_from_briefs(tmp_path: Path) -> None:
    catalog = FlowCatalog(tmp_path)
    catalog.create(_flow_content(enabled=False))

    snapshot = catalog.discover()

    assert len(snapshot.definitions) == 1
    assert snapshot.definitions[0].enabled is False
    assert snapshot.briefs == ()


def test_catalog_reports_invalid_and_duplicate_flow_definitions(tmp_path: Path) -> None:
    flows_dir = WorkspaceLayout.from_root(tmp_path).flows_dir
    flows_dir.mkdir(parents=True)
    (flows_dir / "invalid.md").write_text("not frontmatter", encoding="utf-8")
    (flows_dir / "first.md").write_text(_flow_content("same-flow"), encoding="utf-8")
    (flows_dir / "second.md").write_text(_flow_content("same-flow"), encoding="utf-8")

    snapshot = FlowCatalog(tmp_path).discover()

    assert snapshot.definitions == ()
    messages = {diagnostic.message for diagnostic in snapshot.diagnostics}
    assert "Flow must start with TOML frontmatter." in messages
    assert messages == {
        "Flow must start with TOML frontmatter.",
        "duplicate flow id: same-flow",
    }


def test_catalog_resolves_a_valid_id_from_a_workspace_relative_filename(tmp_path: Path) -> None:
    flows_dir = WorkspaceLayout.from_root(tmp_path).flows_dir
    flows_dir.mkdir(parents=True)
    named_path = flows_dir / "descriptive-name.md"
    named_path.write_text(_flow_content("descriptive-flow"), encoding="utf-8")
    catalog = FlowCatalog(tmp_path)

    definition = catalog.read("descriptive-flow")
    updated = catalog.save(
        _flow_content("descriptive-flow", brief="Updated in place."),
        expected_id="descriptive-flow",
    )

    assert definition.path == Path("lumon/flows/descriptive-name.md")
    assert updated.path == definition.path
    assert updated.brief == "Updated in place."
    assert not (flows_dir / "descriptive-flow.md").exists()


def test_catalog_validates_ids_and_renames_inside_workspace(tmp_path: Path) -> None:
    catalog = FlowCatalog(tmp_path)

    with pytest.raises(FlowValidationError, match="Flow id"):
        catalog.create(_flow_content("../outside"))

    created = catalog.create(_flow_content())
    catalog.create(_flow_content("existing-flow"))
    with pytest.raises(FlowValidationError, match="already exists"):
        catalog.save(_flow_content("existing-flow"), expected_id=created.flow_id)

    renamed = catalog.save(
        _flow_content("renamed-flow", brief="Renamed request."),
        expected_id=created.flow_id,
    )

    assert renamed.flow_id == "renamed-flow"
    assert renamed.path == Path("lumon/flows/renamed-flow.md")
    assert not (tmp_path / "lumon" / "flows" / "custom-flow.md").exists()
    updated = catalog.save(
        _flow_content("renamed-flow", brief="Updated custom request."),
        expected_id=renamed.flow_id,
    )

    assert updated.brief == "Updated custom request."
    assert updated.path == Path("lumon/flows/renamed-flow.md")
    assert tuple(tmp_path.glob("**/.renamed-flow.md.*")) == ()
    assert (
        (tmp_path / "lumon" / "flows" / "renamed-flow.md")
        .read_text(encoding="utf-8")
        .startswith("---\n")
    )


def test_flow_selection_marker_is_removed_and_invalid_markers_are_ignored() -> None:
    selected, status, cleaned = extract_flow_selection(
        '<lumon-flow>{"flow_id":"test-case-generation","status":"selected"}</lumon-flow>\nDone'
    )

    assert selected == "test-case-generation"
    assert status == "selected"
    assert cleaned == "Done"

    invalid, invalid_status, invalid_cleaned = extract_flow_selection(
        '<lumon-flow>{"flow_id":"../outside","status":"selected"}</lumon-flow>Done'
    )
    assert invalid is None
    assert invalid_status == "selected"
    assert invalid_cleaned == "Done"


def test_upgrade_preserves_disabled_and_invalid_overrides_and_deletions(tmp_path: Path) -> None:
    directory = WorkspaceLayout.from_root(tmp_path).flows_dir
    directory.mkdir(parents=True)
    custom = directory / "my-story.md"
    content = _flow_content("lumon-story-planning", enabled=False)
    custom.write_text(content)
    invalid = directory / "lumon-technical-planning.md"
    invalid.write_text("unfinished")
    ensure_planning_workflows(tmp_path)
    assert custom.read_text() == content and invalid.read_text() == "unfinished"
    assert not (directory / "lumon-story-planning.md").exists()
    assert not FlowCatalog(tmp_path).discover().enabled
    custom.unlink()
    invalid.unlink()
    ensure_planning_workflows(tmp_path)
    assert not list(directory.glob("*.md"))


def test_story_workflow_sets_sprint_only_for_approved_new_stories(tmp_path: Path) -> None:
    ensure_planning_workflows(tmp_path)
    catalog = FlowCatalog(tmp_path)
    story = catalog.read("lumon-story-planning").body
    assert "No repository or issue tracker is required" in story
    assert "ask for approval of the content only" in story
    assert "skip Jira and TWG" in story
    assert "Keep this choice across revisions" in story
    assert "## Publish to Jira on request" in story
    assert "Wait for explicit approval" in story
    assert "approved sprint is still active" in story
    assert "Set the Sprint field when creating the Story" in story
    assert "Never fall back to the backlog" in story
    assert "active sprint ID" in story and "Keep its current sprint" in story
    assert "Never write to Jira" in story
    assert "explicit approval to create without a" in story
    assert "A missing sprint or failed query never authorizes the Kanban path" in story
    assert "Set the Sprint field" not in catalog.read("lumon-technical-planning").body


def test_planning_workflows_share_criteria_and_no_jira_choice(tmp_path: Path) -> None:
    ensure_planning_workflows(tmp_path)
    catalog = FlowCatalog(tmp_path)
    story = catalog.read("lumon-story-planning").body
    plan = catalog.read("lumon-technical-planning").body
    assert "`AC1`, `AC2`" in story and "`AC1`, `AC2`" in plan
    assert "Given/When/Then" in story and "traceability table" in plan
    assert "Preserve the Story's IDs" in plan
    assert "Honor a no-Jira Story across revisions" in plan


def test_upgrade_creates_editable_flows_once_without_replacing_user_edits(tmp_path: Path) -> None:
    catalog = FlowCatalog(tmp_path)
    catalog.create(_flow_content("other"))
    ensure_planning_workflows(tmp_path)
    story = catalog.read("lumon-story-planning")
    assert story.planning_skill == story.flow_id
    assert story.path == Path("lumon/flows/lumon-story-planning.md")
    edited = catalog.save(story.content + "\nMy extra check.")
    catalog.delete("lumon-technical-planning")
    ensure_planning_workflows(tmp_path)
    assert catalog.read(story.flow_id) == edited
    assert {flow.flow_id for flow in catalog.discover().definitions} == {"other", story.flow_id}
    with pytest.raises(FlowValidationError, match="already exists"):
        catalog.create(story.content)
    assert catalog.read(story.flow_id) == edited


def test_planning_install_rejects_symlinks_and_invalid_skill_names(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    directory = WorkspaceLayout.from_root(workspace).flows_dir
    directory.parent.mkdir(parents=True)
    external = tmp_path / "external"
    external.mkdir()
    directory.symlink_to(external, target_is_directory=True)
    with pytest.raises(FlowValidationError, match="symbolic"):
        ensure_planning_workflows(workspace)
    assert not list(external.iterdir())
    with pytest.raises(FlowValidationError, match="planning Skill"):
        FlowCatalog(tmp_path).create(
            _flow_content().replace("enabled =", 'planning_skill = "../other"\nenabled =')
        )


def test_migration_does_not_recreate_a_missing_workspace(tmp_path: Path) -> None:
    missing = tmp_path / "deleted"
    with pytest.raises(PreflightError):
        ensure_planning_workflows(missing, workspace_id=uuid4())
    assert not missing.exists()
