"""Contract tests for per-Workspace Dashboard settings."""

from __future__ import annotations

import stat
from pathlib import Path
from uuid import uuid4

import pytest
import tomli_w

from lumon.auto_test.config import AutoTestSettings
from lumon.errors import InvalidInputError, PreflightError
from lumon.workspace.settings import (
    AutoDeliverySettings,
    DeliveryPublishMode,
    FeishuWebhookSettings,
    FlowScheduleSettings,
    JiraSettings,
    WorkspaceSettings,
    WorkspaceSettingsStore,
    masked_webhook_url,
)


def test_settings_round_trip_is_typed_and_owner_only(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    expected = WorkspaceSettings(
        workspace_id,
        FeishuWebhookSettings(
            enabled=True,
            url="https://open.feishu.cn/open-apis/bot/v2/hook/private-token",
        ),
        AutoDeliverySettings(enabled=True),
    )

    store.save(expected)

    assert store.load(workspace_id) == expected
    assert stat.S_IMODE(store.path_for(workspace_id).stat().st_mode) == 0o600
    assert (
        masked_webhook_url(expected.feishu_webhook.url)
        == "https://open.feishu.cn/open-apis/bot/v2/hook/priv*****oken"
    )


def test_old_auto_test_profile_loads_and_drops_removed_capability_settings(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "state")
    workspace_id = uuid4()
    expected = WorkspaceSettings(
        workspace_id,
        auto_test=AutoTestSettings(schedule_expression="0 9 * * 1-5", trigger_jql="project = QA"),
    )
    store.save(expected)
    path = store.path_for(workspace_id)
    legacy = path.read_text(encoding="utf-8").replace(
        "[auto_test]\n",
        '[auto_test]\nuse_capabilities = false\nallowed_mcp_servers = ["qa-db"]\n',
    )
    path.write_text(legacy, encoding="utf-8")

    loaded = store.load(workspace_id)
    assert loaded == expected
    assert path.read_text(encoding="utf-8") == legacy

    store.save(loaded)
    saved = path.read_text(encoding="utf-8")
    assert "use_capabilities" not in saved and "allowed_mcp_servers" not in saved
    assert store.load(workspace_id) == expected


@pytest.mark.parametrize(
    "hooks",
    [
        ("jira.delivery_ready", "mail.delivery_ready"),
        (
            'Check approved Stories.\n\nInclude "verification" and paths like src\\app.py.\n'
            "保留原始證據。",
        ),
        ("x" * 8000,),
    ],
)
def test_auto_delivery_settings_round_trip_trigger_hooks_and_schedule(
    tmp_path: Path, hooks: tuple[str, ...]
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    expected = WorkspaceSettings(
        workspace_id,
        auto_delivery=AutoDeliverySettings(
            enabled=True,
            trigger_hooks=hooks,
            schedule_expression="0 9 * * 1-5",
        ),
    )

    store.save(expected)

    assert store.load(workspace_id).auto_delivery == expected.auto_delivery


def test_legacy_delivery_notifications_default_on_and_reject_invalid_flags(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path)
    workspace_id = uuid4()
    path = store.path_for(workspace_id)
    path.parent.mkdir(parents=True)
    legacy = f'schema_version = 1\nworkspace_id = "{workspace_id}"\n[auto_delivery]\n'
    path.write_text(legacy, encoding="utf-8")
    assert store.load(workspace_id).auto_delivery.feishu_notifications is True
    assert path.read_text(encoding="utf-8") == legacy
    path.write_text(legacy + 'feishu_notifications = "false"\n', encoding="utf-8")
    with pytest.raises(PreflightError, match="Feishu notifications"):
        store.load(workspace_id)


def test_muting_feishu_preserves_the_delivery_execution_policy() -> None:
    original = AutoDeliverySettings(enabled=True)
    muted = AutoDeliverySettings(enabled=True, feishu_notifications=False)
    assert original.same_execution_policy(muted)
    assert not muted.same_execution_policy(AutoDeliverySettings(enabled=False))
    assert not muted.same_execution_policy(AutoDeliverySettings(enabled=True, trigger_jql="x"))
    assert not muted.same_execution_policy(
        AutoDeliverySettings(enabled=True, publish_mode=DeliveryPublishMode.DIRECT)
    )


@pytest.mark.parametrize("mode", list(DeliveryPublishMode))
def test_delivery_trigger_and_publish_policy_round_trip(
    tmp_path: Path, mode: DeliveryPublishMode
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "state")
    workspace_id = uuid4()
    delivery = AutoDeliverySettings(
        jira_site="test.atlassian.net",
        trigger_jql="project = TEST AND Flagged = Impediment ORDER BY updated ASC",
        publish_mode=mode,
        target_branch="release/2026",
    )
    store.save(WorkspaceSettings(workspace_id, auto_delivery=delivery))
    assert store.load(workspace_id).auto_delivery == delivery
    assert store.load(uuid4()).auto_delivery.publish_mode == DeliveryPublishMode.LOCAL


def test_old_delivery_profile_never_acquires_publishing_permission(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "state")
    workspace_id = uuid4()
    store.save(WorkspaceSettings(workspace_id, auto_delivery=AutoDeliverySettings(enabled=True)))
    path = store.path_for(workspace_id)
    lines = [
        line
        for line in path.read_text().splitlines()
        if not line.startswith(
            ("jira_site =", "trigger_jql =", "publish_mode =", "target_branch =")
        )
    ]
    path.write_text("\n".join(lines), encoding="utf-8")
    old = store.load(workspace_id).auto_delivery
    assert old.enabled
    assert old.jira_site == old.trigger_jql == old.target_branch == ""
    assert old.publish_mode == DeliveryPublishMode.LOCAL


@pytest.mark.parametrize(
    "branch",
    [
        "--force",
        "../main",
        "main..other",
        "branch@{1}",
        "a//b",
        ".hidden",
        "foo.lock",
        "a/.hidden/b",
        "refs/main/",
        "bad branch",
        "main\x00",
        "a:b",
        "@",
        "main.",
    ],
)
def test_invalid_submission_branch_cannot_replace_a_profile(tmp_path: Path, branch: str) -> None:
    store = WorkspaceSettingsStore(tmp_path / "state")
    workspace_id = uuid4()
    store.save(WorkspaceSettings(workspace_id))
    snapshot = store.path_for(workspace_id).read_bytes()
    with pytest.raises(InvalidInputError, match="branch"):
        store.save(
            WorkspaceSettings(
                workspace_id, auto_delivery=AutoDeliverySettings(target_branch=branch)
            )
        )
    assert store.path_for(workspace_id).read_bytes() == snapshot


@pytest.mark.parametrize(
    "site",
    [
        "https://test.atlassian.net",
        "user:password@test.atlassian.net",
        "localhost",
        "test.atlassian.net/path",
    ],
)
def test_jira_site_cannot_contain_credentials_or_urls(tmp_path: Path, site: str) -> None:
    with pytest.raises(InvalidInputError) as error:
        WorkspaceSettingsStore(tmp_path / "state").save(
            WorkspaceSettings(uuid4(), auto_delivery=AutoDeliverySettings(jira_site=site))
        )
    assert site not in str(error.value)


@pytest.mark.parametrize(
    ("legacy_hook", "switch", "other_project", "expected", "board"),
    [
        ("managed", None, "TEST", True, 186),
        ("managed", False, "TEST", False, None),
        ("managed", None, "OTHER", False, None),
        ("twg.create_bug", None, "TEST", True, None),
        ("Send a message when the report is ready.", None, "TEST", False, None),
    ],
)
def test_legacy_scan_jira_settings_migrate_on_load_and_save(
    tmp_path: Path,
    legacy_hook: str,
    switch: bool | None,
    other_project: str,
    expected: bool,
    board: int | None,
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    store.save(WorkspaceSettings(workspace_id))
    managed = (
        "After this Auto Scan finishes its read-only review and generates a report, "
        "create Jira Bug cards for confirmed findings from THIS run only.\n\n"
        "Target: project TEST on test.atlassian.net. Use Scrum board ID 186."
    )
    scan: dict[str, object] = {
        "enabled": True,
        "lookback_days": 14,
        "schedule_expression": "0 9 * * 1-5",
        "trigger_hooks": [managed if legacy_hook == "managed" else legacy_hook],
    }
    if switch is not None:
        scan["create_jira_bugs"] = switch
    original = tomli_w.dumps(
        {
            "schema_version": 1,
            "workspace_id": str(workspace_id),
            "auto_scan": scan,
            "auto_test": {"jira_site": "test.atlassian.net", "jira_project": other_project},
        }
    )
    store.path_for(workspace_id).write_text(original, encoding="utf-8")

    settings = store.load(workspace_id)
    assert settings.auto_scan.enabled
    assert settings.auto_scan.create_jira_bugs is expected
    assert settings.auto_scan.jira_board_id == board
    assert settings.auto_scan.lookback_days == 14
    assert settings.auto_scan.schedule_expression == "0 9 * * 1-5"
    assert settings.auto_test.jira_project == other_project
    assert settings.jira == (JiraSettings("test.atlassian.net", "TEST") if expected else None)
    assert store.path_for(workspace_id).read_text(encoding="utf-8") == original
    store.save(settings)
    saved = store.path_for(workspace_id).read_text(encoding="utf-8")
    assert "trigger_hooks" not in saved.partition("[auto_scan]")[2]
    assert store.load(workspace_id) == settings
    assert not store.load(uuid4()).auto_scan.create_jira_bugs
    assert stat.S_IMODE(store.path_for(workspace_id).stat().st_mode) == 0o600


@pytest.mark.parametrize("prompt", ["x" * 8001, "private-prompt\x00", "private-prompt\x7f"])
def test_auto_delivery_rejects_unsafe_prompts_without_echoing_them(
    tmp_path: Path, prompt: str
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    store.save(WorkspaceSettings(workspace_id))
    snapshot = store.path_for(workspace_id).read_bytes()

    with pytest.raises(InvalidInputError) as error:
        settings = WorkspaceSettings(
            workspace_id, auto_delivery=AutoDeliverySettings(trigger_hooks=(prompt,))
        )
        store.save(settings)

    assert prompt not in str(error.value)
    assert store.path_for(workspace_id).read_bytes() == snapshot


def test_auto_delivery_empty_prompt_is_allowed_only_when_disabled(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    store.save(
        WorkspaceSettings(workspace_id, auto_delivery=AutoDeliverySettings(trigger_hooks=()))
    )
    snapshot = store.path_for(workspace_id).read_bytes()

    assert store.load(workspace_id).auto_delivery.trigger_hooks == ()
    with pytest.raises(InvalidInputError, match="requires a trigger prompt"):
        store.save(
            WorkspaceSettings(
                workspace_id,
                auto_delivery=AutoDeliverySettings(enabled=True, trigger_hooks=()),
            )
        )
    assert store.path_for(workspace_id).read_bytes() == snapshot


def test_flow_schedules_round_trip_and_old_profiles_default_to_unscheduled(
    tmp_path: Path,
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    store.save(WorkspaceSettings(workspace_id))

    assert store.load(workspace_id).flow_schedules == ()

    expected = WorkspaceSettings(
        workspace_id,
        flow_schedules=(
            FlowScheduleSettings("auto-guard", enabled=True, schedule_expression="0 8 * * 1-5"),
        ),
    )
    store.save(expected)

    assert store.load(workspace_id) == expected


@pytest.mark.parametrize(
    "schedules",
    [
        (FlowScheduleSettings("../unsafe"),),
        (FlowScheduleSettings("auto-guard"), FlowScheduleSettings("auto-guard")),
        (FlowScheduleSettings("auto-guard", schedule_expression="not cron"),),
    ],
)
def test_flow_schedules_reject_invalid_ids_duplicates_and_cron(
    tmp_path: Path,
    schedules: tuple[FlowScheduleSettings, ...],
) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")

    with pytest.raises(InvalidInputError):
        store.save(WorkspaceSettings(uuid4(), flow_schedules=schedules))


def test_settings_reject_profile_for_another_workspace(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    first = uuid4()
    second = uuid4()
    store.save(WorkspaceSettings(first))
    path = store.path_for(first)
    path.write_text(
        path.read_text(encoding="utf-8").replace(str(first), str(second)),
        encoding="utf-8",
    )

    with pytest.raises(PreflightError, match="does not match"):
        store.load(first)


def test_settings_reject_credentials_and_mask_webhook_token(tmp_path: Path) -> None:
    store = WorkspaceSettingsStore(tmp_path / "lumon")
    workspace_id = uuid4()
    with pytest.raises(InvalidInputError, match="must not contain credentials"):
        store.save(
            WorkspaceSettings(
                workspace_id,
                FeishuWebhookSettings(
                    url="https://user:secret@open.feishu.cn/open-apis/bot/v2/hook/token"
                ),
            )
        )

    assert (
        masked_webhook_url("https://user:secret@open.feishu.cn/open-apis/bot/v2/hook/token")
        == "https://open.feishu.cn/open-apis/bot/v2/hook/t***n"
    )
