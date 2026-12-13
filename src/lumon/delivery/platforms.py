"""Workspace test targets available to a delivery verification driver."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from dataclasses import dataclass
from uuid import UUID

from lumon.auto_test.config import AutoTestSettings, SavedLoginProfile
from lumon.auto_test.diagnostics import TestRedactor
from lumon.auto_test.platforms import (
    planner_platform_context,
    platform_account_pool,
    platform_profiles,
)
from lumon.errors import PreflightError
from lumon.workspace.config import load_workspace_config
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore


def delivery_platforms(store: WorkspaceSettingsStore, workspace_id: UUID) -> AutoTestSettings:
    registration = WorkspaceRegistry(store.layout.root).find(workspace_id)
    if not registration:
        raise PreflightError("Workspace is not registered.")
    layout = WorkspaceLayout.from_root(registration.path)
    repositories = load_workspace_config(layout.workspace_config).repositories
    enabled = {repo.name for repo in repositories if repo.auto_delivery}
    profiles = store.load_test_platforms(workspace_id).platforms
    if profiles is None:
        profiles = platform_profiles(store.load(workspace_id).auto_test)
    return AutoTestSettings(platforms=tuple(p for p in profiles if p.repository in enabled))


def _revision(settings: AutoTestSettings) -> str:
    # Account references are positional. Reject stale selections after an edit.
    return hashlib.sha256(settings.model_dump_json().encode()).hexdigest()


def platform_context(workspace_id: UUID, settings: AutoTestSettings, clean: TestRedactor) -> str:
    if not settings.platforms:
        return "[]"
    return json.dumps(
        {
            "workspace_id": str(workspace_id),
            "revision": _revision(settings),
            "python": sys.executable,
            "targets": planner_platform_context(settings, redact=clean, include_usernames=False),
        },
        ensure_ascii=False,
    )


@dataclass(frozen=True, slots=True, repr=False)
class VerificationTarget:
    startup_command: str
    build_command: str
    username: str | None = None
    password: str | None = None


def verification_target(
    workspace_id: str,
    revision: str,
    platform_name: str,
    environment_name: str,
    account_id: str | None = None,
) -> VerificationTarget:
    """Return only the selected target to a local test driver, without printing credentials."""
    store = WorkspaceSettingsStore()
    uid = UUID(workspace_id)
    if not store.load(uid).auto_delivery.enabled:
        raise PreflightError("Auto Delivery is disabled.")
    settings = delivery_platforms(store, uid)
    if revision != _revision(settings):
        raise PreflightError("Test platforms changed. Select a current target.")
    for index, profile in enumerate(settings.platforms or (), 1):
        if profile.name != platform_name:
            continue
        for number, env in enumerate(profile.environments, 1):
            if env.name != environment_name:
                continue
            if account_id is None:
                return VerificationTarget(env.startup_command, env.build_command)
            account = platform_account_pool(index, number, env).get(account_id)
            if account is None:
                raise PreflightError("The account is unavailable for this test environment.")
            if isinstance(account, SavedLoginProfile):
                password = account.password.get_secret_value() if account.password else None
                return VerificationTarget(
                    env.startup_command, env.build_command, account.username, password
                )
            return VerificationTarget(
                env.startup_command,
                env.build_command,
                os.environ.get(account.username_variable),
                os.environ.get(account.password_variable),
            )
    raise PreflightError("The requested test environment is unavailable.")
