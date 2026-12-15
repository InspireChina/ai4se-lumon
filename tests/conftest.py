"""Shared fixtures for the Lumon v1 test surface."""

from __future__ import annotations

import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lumon.skills.installer import SkillInstaller
from lumon.tools.setup import DependencyCheck, SetupInspector, SetupReport
from lumon.visual import environment
from lumon.workspace.initializer import WorkspaceInitializer
from lumon.workspace.registry import WorkspaceRegistry
from lumon.workspace.settings import WorkspaceSettingsStore


@pytest.fixture(autouse=True)
def isolated_home(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path_factory.mktemp("isolated-home")
    monkeypatch.setenv("HOME", str(home))
    for name in ("LUMON_HOME", "CODEX_HOME", "CODEX_SQLITE_HOME"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def isolate_visual_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Request/prompt tests must not inspect the developer's SDKs or Docker daemon."""

    def snapshot(*, refresh: bool = False) -> environment.EnvironmentSnapshot:
        del refresh
        return environment.EnvironmentSnapshot("2026-10-22T00:00:00+00:00", ())

    monkeypatch.setattr(environment, "get_environment", snapshot)


@pytest.fixture(autouse=True)
def isolate_setup_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """General command tests must not inspect the developer's CLI logins."""
    report = SetupReport(
        tuple(DependencyCheck(name, "ready") for name in ("git", "gh", "codex")), ()
    )

    def inspect(_self: SetupInspector) -> SetupReport:
        return report

    monkeypatch.setattr(SetupInspector, "inspect", inspect)


@pytest.fixture
def skills_root(tmp_path: Path) -> Path:
    return tmp_path / "home" / ".agents" / "skills"


@pytest.fixture
def initializer(skills_root: Path, tmp_path: Path) -> WorkspaceInitializer:
    return WorkspaceInitializer(
        skill_installer=SkillInstaller(skills_root=skills_root),
        registry=WorkspaceRegistry(tmp_path / "lumon-home"),
        settings_store=WorkspaceSettingsStore(tmp_path / "lumon-home"),
        now=lambda: datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
    )


@pytest.fixture
def offline_codex(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A detached worker must never resolve the developer's Codex executable."""
    binary = tmp_path / "codex"
    binary.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "sys.stdin.read()\n"
        "home = Path(os.environ['LUMON_HOME']) / 'codex-agent'\n"
        "assert str(home) == os.environ['CODEX_HOME'] == os.environ['CODEX_SQLITE_HOME']\n"
        "gate = Path(__file__).with_name('release-worker')\n"
        "for i in range(500):\n"
        "    if gate.exists(): break\n"
        "    time.sleep(0.02)\n"
        "print(json.dumps({'type':'item.completed', 'item':{'type':'agent_message',"
        "'text':'# Draft password=hidden'}}))\n"
        "print(json.dumps({'type':'turn.completed'}))\n"
    )
    binary.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    return tmp_path / "release-worker"
