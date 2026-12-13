"""Delivery can use a single approved test account without exposing the account pool."""

import json
from pathlib import Path

import pytest
from pydantic import SecretStr

from lumon.auto_test.config import (
    AutoTestPlatformSettings,
    PlatformEnvironment,
    PlatformProfile,
    SavedLoginProfile,
)
from lumon.auto_test.diagnostics import TestRedactor as Redactor
from lumon.delivery.platforms import delivery_platforms, platform_context, verification_target
from lumon.errors import PreflightError
from lumon.skills.installer import SkillInstaller
from lumon.workspace.config import WorkspaceConfig
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.model import InitRequest, RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import AutoDeliverySettings, WorkspaceSettings, WorkspaceSettingsStore


def test_delivery_uses_only_registered_targets_and_rejects_stale_accounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    monkeypatch.setenv("LUMON_HOME", str(state))
    registry = WorkspaceRegistry(state)
    store = WorkspaceSettingsStore(state)
    workspace = tmp_path / "workspace"
    WorkspaceInitializer(
        skill_installer=SkillInstaller(tmp_path / "skills"),
        registry=registry,
        settings_store=store,
    ).initialize(InitRequest(workspace, name="lab"))
    uid = registry.list()[0].workspace_id
    repo = RepositoryRecord("portal", "https://example.com/portal", "repos/portal", "main")
    other = RepositoryRecord(
        "other", "https://example.com/other", "repos/other", "main", auto_delivery=False
    )
    WorkspaceConfig("lab", (repo, other)).write(
        WorkspaceLayout.from_root(workspace).workspace_config
    )
    store.save(WorkspaceSettings(uid, auto_delivery=AutoDeliverySettings(enabled=True)))
    account = SavedLoginProfile(
        username="private-user",
        password=SecretStr("private-password"),
        note="Manager private-user private-password",
    )
    env = PlatformEnvironment(
        name="Dev",
        kind="development",
        accounts=(account,),
        startup_command="npm run private",
        app_url="https://example.com",
    )
    target = PlatformProfile(
        name="Portal", platform="web", repository="portal", environments=(env,)
    )
    excluded = target.model_copy(update={"name": "Excluded", "repository": "other"})
    store.save_test_platforms(uid, AutoTestPlatformSettings(platforms=(excluded, target)))
    settings = delivery_platforms(store, uid)
    context = platform_context(uid, settings, Redactor.from_settings(settings, {}))
    assert "Excluded" not in context and "Manager" in context and "QA-1-1-1" in context
    for value in ("private-user", "private-password", "npm run private"):
        assert value not in context
    revision = str(json.loads(context)["revision"])
    guest = verification_target(str(uid), revision, "Portal", "Dev")
    assert guest.username is guest.password is None
    selected = verification_target(str(uid), revision, "Portal", "Dev", "QA-1-1-1")
    assert selected.startup_command == env.startup_command
    assert selected.username == account.username and selected.password == "private-password"
    assert "private" not in repr(selected)
    with pytest.raises(PreflightError, match="account"):
        verification_target(str(uid), revision, "Portal", "Dev", "QA-1-2-1")
    with pytest.raises(PreflightError, match="environment"):
        verification_target(str(uid), revision, "Excluded", "Dev", "QA-1-1-1")
    store.save_test_platforms(uid, AutoTestPlatformSettings(platforms=()))
    with pytest.raises(PreflightError, match="changed"):
        verification_target(str(uid), revision, "Portal", "Dev", "QA-1-1-1")
