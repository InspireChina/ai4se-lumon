"""Local project distribution must not copy Workspace state or modify team files."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from lumon.capabilities.catalog import CapabilityCatalog, CapabilityValidationError
from lumon.cli.app import app
from lumon.dashboard.routes import create_app
from lumon.dashboard.service import DashboardService
from lumon.errors import InvalidInputError, PreflightError
from lumon.flows.catalog import FlowCatalog, FlowValidationError
from lumon.tools.storage import atomic_write
from lumon.workspace.config import WorkspaceConfig
from lumon.workspace.export import build_workspace_export
from lumon.workspace.manifest import WorkspaceManifest
from lumon.workspace.model import RepositoryRecord
from lumon.workspace.registry import WorkspaceRegistry


def _doc(identifier: str, body: str = "Follow the project rules.", flags: str = "") -> str:
    return (
        f'---\nid = "{identifier}"\nname = "Sample"\n'
        "brief = 'Review: \"changes\" # 檢查'\n"
        f"{flags}\n---\n\n{body}\n"
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "source"
    WorkspaceConfig(
        "Sample",
        (
            RepositoryRecord(
                "api",
                "https://user:discard@host.invalid/org/api.git?access_token=discard",
                "repos/api",
                "release/1",
                "team_github",
            ),
            RepositoryRecord("web", "git@host.invalid:org/web.git", "repos/web", "main"),
        ),
    ).write(root / "lumon/workspace.toml")
    WorkspaceManifest.create("Sample", "1").write(root / "lumon/manifest.json")
    _write(
        root / "AGENTS.md",
        (
            "# Team rules\nRun checks.\nUse `lumon/flows/review.md`.\n"
            "## Feishu Bot\nDo not copy this section.\n### Extra\nInternal only.\n"
            "## Project\nKeep local changes.\n- Webhook settings\n- 定時任務\n"
        ),
    )
    FlowCatalog(root).create(
        _doc(
            "review",
            (
                "[helper](lumon/capabilities/alias.md#usage) and `lumon/capabilities/alias.md`.\n"
                "Ignore [server](lumon/flows/private.md)."
            ),
        )
    )
    FlowCatalog(root).create(_doc("private", "/home/ignored/data", "export = false"))
    FlowCatalog(root).create(_doc("paused", flags="enabled = false"))
    _write(root / "lumon/capabilities/alias.md", _doc("helper", flags="export = true"))
    CapabilityCatalog(root).create(_doc("server", flags="export = false"))
    CapabilityCatalog(root).create(_doc("off", flags="enabled = false"))
    _write(root / "scripts/common.py", 'print("ready")\n')
    _write(root / "bin/doctor", "#!/bin/sh\necho ok\n").chmod(0o750)
    return root


def test_compile_local_rules_repositories_skills_and_tools(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "team"
    report = build_workspace_export(source).publish(output=output)
    assert report.safe and not report.dry_run
    assert set(report.create) == {
        ".workspace-export.json",
        "AGENTS.md",
        "README.md",
        "bin/doctor",
        "scripts/common.py",
        ".agents/skills/review/SKILL.md",
        ".agents/skills/helper/SKILL.md",
    }
    agents = (output / "AGENTS.md").read_text()
    for value in (
        "Run checks.",
        "Keep local changes.",
        "release/1",
        "org/api",
        "team_github",
        "org/web",
        "main",
        "bin/doctor",
        "scripts/common.py",
        ".agents/skills/helper/",
    ):
        assert value in agents
    for value in (
        "discard",
        "host.invalid",
        "user:",
        "Feishu",
        "Internal only",
        "Webhook",
        "定時任務",
        "lumon/",
        "Do not copy",
    ):
        assert value not in agents
    readme = (output / "README.md").read_text()
    assert "git clone" in readme and "git pull" in readme and "./bin/doctor" in readme
    assert "Codex CLI" in readme and "Claude Code" in readme
    skill = (output / ".agents/skills/review/SKILL.md").read_text()
    assert skill.startswith(
        '---\nname: "review"\ndescription: "Review: \\"changes\\" # 檢查"\n---\n'
    )
    assert "[helper](../helper/SKILL.md#usage)" in skill
    assert "`.agents/skills/helper/SKILL.md`" in skill
    assert "server (not exported)" in skill
    assert "lumon/" not in skill and "enabled =" not in skill
    assert (output / "bin/doctor").stat().st_mode & 0o111
    assert not (output / "scripts/common.py").stat().st_mode & 0o111


def test_stock_template_keeps_project_guidance_without_server_steps(source: Path) -> None:
    template = Path(__file__).parents[1] / "src/lumon/workspace/templates/AGENTS.md"
    _write(source / "AGENTS.md", template.read_text())
    files = build_workspace_export(source).files
    rules = next(item.content.decode() for item in files if item.path == "AGENTS.md")
    assert "## 验证" in rules
    assert "lumon/" not in rules and "飞书 Agent" not in rules and "Webhook" not in rules


def test_export_opt_out_does_not_disable_agent_discovery(source: Path) -> None:
    flows = FlowCatalog(source)
    capabilities = CapabilityCatalog(source)
    assert flows.read("review").export
    assert not flows.read("private").export
    assert "private" in {brief.flow_id for brief in flows.discover().briefs}
    assert not capabilities.read("server").export
    assert "server" in {brief.capability_id for brief in capabilities.discover().briefs}
    with pytest.raises(FlowValidationError, match="export must be boolean"):
        flows.create(_doc("bad", flags='export = "false"'))
    with pytest.raises(CapabilityValidationError, match="export must be boolean"):
        capabilities.create(_doc("bad", flags="export = 0"))
    selected = build_workspace_export(source, include=("review", "helper"), exclude=("review",))
    assert {f.path for f in selected.files if "SKILL.md" in f.path} == {
        ".agents/skills/helper/SKILL.md"
    }
    for identifier in ("private", "server", "paused", "off", "unknown"):
        with pytest.raises(InvalidInputError, match="included ID"):
            build_workspace_export(source, include=(identifier,))
    capabilities.create(_doc("review"))
    with pytest.raises(PreflightError, match="share Skill ID"):
        build_workspace_export(source)


def test_copy_excludes_state_keys_caches_and_links(source: Path, tmp_path: Path) -> None:
    for path in (
        "lumon/logs/events",
        "lumon/tmp/cache",
        "lumon/artifacts/run",
        "lumon/runs/history",
        "lumon/worktrees/demo",
        "repos/api/data",
        "lumon/flows/sequence.puml",
        ".env",
        "scripts/__pycache__/test.pyc",
        "bin/node_modules/dep",
        "scripts/.venv/file",
        "scripts/.DS_Store",
        "scripts/test-results/run",
        "bin/.env.local",
        "scripts/.env",
        "bin/sign.key",
        "scripts/key.pem",
        "bin/identity.p12",
        "scripts/my-SECRET-file",
        "scripts/webhook.json",
        "scripts/platforms.enc",
        "scripts/auto-test-platforms.json",
        "scripts/manifest.json",
        "scripts/lumon/runs/log",
        "scripts/repos/code",
        "scripts/.git/config",
    ):
        _write(source / path, "/Users/ignored/private")
    outside = _write(tmp_path / "outside/key", "/home/ignored/password")
    (source / "bin/escape").symlink_to(outside)
    (source / "scripts/linked").symlink_to(outside.parent, target_is_directory=True)
    (source / "scripts/alias").hardlink_to(outside)
    (source / "scripts/internal").symlink_to(source / "lumon/manifest.json")
    result = build_workspace_export(source).publish(dry_run=True)
    assert {path for path in result.create if path.startswith(("bin/", "scripts/"))} == {
        "bin/doctor",
        "scripts/common.py",
    }
    assert not any(path.startswith(("repos/", "lumon/")) for path in result.create)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("lumon:v1:dummy-unit-test", "encrypted Workspace settings"),
        ("-----BEGIN OPENSSH PRIVATE KEY-----\nexample", "private key"),
        ("Authorization: Bearer " + "dummy-unit-test", "Bearer token"),
        ('{"api_key":"dummy-unit-test"}', "credential assignment"),
        ("SERVICE_API_TOKEN='dummy-unit-test'", "credential assignment"),
        ("ghp_" + "x" * 32, "API token"),
        ("https://example.invalid/webhooks/dummy-unit-test", "webhook URL"),
        ("https://example.invalid/open-apis/bot/v2/hook/dummy-unit-test", "webhook URL"),
        ("https://user:dummy-unit-test@example.invalid/org/repo", "URL credentials"),
        ("https://dummy-unit-test@example.invalid/", "URL credentials"),
        ("/Users/dummy-unit-test/src", "personal home path"),
        ("/home/dummy-unit-test/data", "personal home path"),
        (r"\/home\/dummy-unit-test\/data", "personal home path"),
        ("%2FUsers%2Fdummy-unit-test%2Fwork", "personal home path"),
    ],
)
def test_block_before_output_or_archive(
    source: Path, tmp_path: Path, text: str, reason: str
) -> None:
    _write(source / "scripts/bad.sh", text)
    for dry_run in (True, False):
        with pytest.raises(PreflightError) as blocked:
            build_workspace_export(source).publish(
                output=tmp_path / "out", archive=tmp_path / "out.tar.gz", dry_run=dry_run
            )
        assert "scripts/bad.sh" in str(blocked.value)
        assert reason in str(blocked.value)
        assert "dummy-unit-test" not in str(blocked.value)
        assert not (tmp_path / "out").exists()
        assert not (tmp_path / "out.tar.gz").exists()


def test_scan_instructions_skill_brief_and_binary(source: Path) -> None:
    injected = "/home/operator/data"
    _write(source / "AGENTS.md", f"## Webhook\n{injected}")
    with pytest.raises(PreflightError, match="AGENTS.md.*personal home"):
        build_workspace_export(source)
    _write(source / "AGENTS.md", "Follow the guidelines.")
    capability = source / "lumon/capabilities/alias.md"
    original = capability.read_text()
    for content in (original.replace("Review:", injected), original + injected):
        _write(capability, content)
        with pytest.raises(PreflightError, match="alias.md.*personal home"):
            build_workspace_export(source)
    _write(capability, original)
    (source / "bin/doctor").write_bytes(b"\xff\xfe")
    with pytest.raises(PreflightError, match="bin/doctor.*UTF-8"):
        build_workspace_export(source)


def test_allow_code_calls_and_regex_patterns_without_real_secrets(source: Path) -> None:
    _write(
        source / "scripts/helper.py",
        (
            "import re\n"
            "SQL_TOKEN = re.compile(r'\\w+')\n"
            "user, password = load_settings('dev')\n"
            'BAD_PATHS = re.compile(r"/Users/|/private/")\n'
            'TOKEN_FROM_ENV = "$API_TOKEN"\n'
            "if password:\n"
            "    return\n"
            "password = None\n"
        ),
    )
    result = build_workspace_export(source).publish(dry_run=True)
    assert result.safe
    assert "scripts/helper.py" in result.create


def test_repeat_preserves_team_files_and_reports_changes(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "team"
    unrelated = [
        _write(output / ".git/config", "git config"),
        _write(output / "scripts/extra", "local notes"),
        _write(output / ".agents/skills/extra/SKILL.md", "team skill"),
        _write(output / "CONTRIBUTING.md", "write tests"),
    ]
    original = {path: path.read_bytes() for path in unrelated}
    first = build_workspace_export(source)
    preview = first.publish(output=output, dry_run=True)
    assert not (output / "AGENTS.md").exists()
    assert first.publish(output=output).create == preview.create
    assert first.publish(output=output).unchanged == preview.create
    _write(source / "bin/doctor", "check again\n")
    (source / "scripts/common.py").unlink()
    _write(source / "scripts/new", "new tool")
    second = build_workspace_export(source, exclude=("review",))
    plan = second.publish(output=output, dry_run=True)
    assert plan.remove == (".agents/skills/review/SKILL.md", "scripts/common.py")
    assert "scripts/new" in plan.create
    assert "bin/doctor" in plan.update and "AGENTS.md" in plan.update
    assert (output / "scripts/common.py").exists()
    assert not (output / "scripts/new").exists()
    assert second.publish(output=output).remove == plan.remove
    assert not (output / ".agents/skills/review").exists()
    assert not (output / "scripts/common.py").exists()
    assert (output / "bin/doctor").read_text() == "check again\n"
    assert {path: path.read_bytes() for path in unrelated} == original


def test_refuse_conflicts_and_modified_stale_files(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "team"
    same = _write(output / "scripts/common.py", "team code")
    snapshot = build_workspace_export(source)
    with pytest.raises(PreflightError, match="unmanaged"):
        snapshot.publish(output=output)
    assert same.read_text() == "team code" and not (output / "AGENTS.md").exists()
    same.unlink()
    snapshot.publish(output=output)
    same.write_text("local edit")
    (source / "scripts/common.py").unlink()
    with pytest.raises(PreflightError, match="modified locally"):
        build_workspace_export(source).publish(output=output)
    assert same.read_text() == "local edit"


def test_reject_symlink_destination_and_forged_cleanup(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.mkdir()
    git = _write(output / ".git/config", "keep")
    (output / "scripts").symlink_to(git.parent, target_is_directory=True)
    snapshot = build_workspace_export(source)
    with pytest.raises(PreflightError, match="symbolic link"):
        snapshot.publish(output=output)
    assert not (git.parent / "common.py").exists()
    (output / "scripts").unlink()
    snapshot.publish(output=output)
    index = output / ".workspace-export.json"
    for name in (".git/config", "../other", "scripts/../../other", "/etc/file", "notes.md"):
        payload = json.loads(index.read_text())
        payload["files"][name] = hashlib.sha256(b"keep").hexdigest()
        index.write_text(json.dumps(payload))
        with pytest.raises(PreflightError):
            snapshot.publish(output=output)
        assert git.read_text() == "keep"
    with pytest.raises(PreflightError, match="separate"):
        snapshot.publish(output=source)
    with pytest.raises(PreflightError, match=".git"):
        snapshot.publish(archive=output / ".git/file.tar.gz")


def test_deterministic_archive_uses_only_checked_snapshot(source: Path, tmp_path: Path) -> None:
    snapshot = build_workspace_export(source)
    output = tmp_path / "repo"
    _write(output / ".git/config", "never include")
    _write(output / "personal.txt", "never include")
    _write(source / "bin/doctor", "/Users/changed/after-check")
    package = tmp_path / "project.tar.gz"
    result = snapshot.publish(output=output, archive=package)
    assert package.read_bytes() == snapshot.archive_bytes()
    with tarfile.open(package, "r:gz") as archive:
        assert set(archive.getnames()) == set(result.create)
        for member in archive.getmembers():
            assert member.isfile() and not member.uname and not member.gname
            content = archive.extractfile(member)
            assert content and content.read() == (output / member.name).read_bytes()
        assert archive.getmember("bin/doctor").mode == 0o755


def test_repeated_export_updates_own_archive_only(source: Path, tmp_path: Path) -> None:
    output = tmp_path / "team"
    archive = output / "project.tar.gz"
    snapshot = build_workspace_export(source)
    snapshot.publish(output=output, archive=archive, dry_run=True)
    assert not output.exists()
    snapshot.publish(output=output, archive=archive)
    second = build_workspace_export(source, exclude=("review",))
    second.publish(output=output, archive=archive)
    assert archive.read_bytes() == second.archive_bytes()
    archive.write_bytes(b"other package")
    with pytest.raises(PreflightError, match="unmanaged archive"):
        snapshot.publish(output=output, archive=archive)
    assert archive.read_bytes() == b"other package"
    assert not (output / ".agents/skills/review").exists()


def test_archive_write_failure_restores_previous_files_and_index(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "team"
    archive = tmp_path / "project.tar.gz"
    first = build_workspace_export(source)
    first.publish(output=output)
    before = {path: path.read_bytes() for path in output.rglob("*") if path.is_file()}
    _write(source / "bin/doctor", "new version")
    _write(source / "scripts/add", "new file")
    second = build_workspace_export(source, exclude=("review",))

    def fail_archive(path: Path, content: bytes, mode: int = 0o600) -> None:
        if path == archive:
            raise PreflightError("archive failed")
        atomic_write(path, content, mode)

    monkeypatch.setattr("lumon.workspace.export_files.atomic_write", fail_archive)
    with pytest.raises(PreflightError, match="archive"):
        second.publish(output=output, archive=archive)
    assert not archive.exists()
    assert before == {path: path.read_bytes() for path in output.rglob("*") if path.is_file()}
    assert not first.publish(output=output, dry_run=True).update


def test_concurrent_directory_exports_leave_one_consistent_snapshot(
    source: Path, tmp_path: Path
) -> None:
    output = tmp_path / "team"
    snapshots = [build_workspace_export(source, include=(name,)) for name in ("review", "helper")]
    with ThreadPoolExecutor(max_workers=2) as pool:
        jobs = [pool.submit(item.publish, output=output) for item in snapshots]
        assert all(job.result().safe for job in jobs)
    plans = [item.publish(output=output, dry_run=True) for item in snapshots]
    assert sum(not plan.update for plan in plans) == 1
    assert len(list(output.rglob("SKILL.md"))) == 1


def test_tool_can_reference_environment_without_exporting_a_value(source: Path) -> None:
    _write(source / "scripts/client.py", 'api_token = os.getenv("API_TOKEN")\n')
    _write(source / "bin/check-env.sh", 'echo "$HOME"\n')
    snapshot = build_workspace_export(source)
    assert "scripts/client.py" in snapshot.publish(dry_run=True).create
    readme = next(item.content.decode() for item in snapshot.files if item.path == "README.md")
    assert "sh ./bin/check-env.sh" in readme


def test_cli_export_path_uuid_and_json(
    source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LUMON_HOME", str(tmp_path / "state"))
    runner = CliRunner()
    output = tmp_path / "team"
    preview = runner.invoke(
        app, ["workspace", "export", str(source), "--dry-run", "--output", str(output), "--json"]
    )
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.stdout)["dry_run"] and not output.exists()
    registration = WorkspaceRegistry().register(source)
    archive = tmp_path / "team.tar.gz"
    result = runner.invoke(
        app,
        [
            "workspace",
            "export",
            str(registration.workspace_id),
            "--output",
            str(output),
            "--archive",
            str(archive),
            "--include",
            "review",
            "--include",
            "helper",
            "--exclude",
            "helper",
            "--json",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["safe"]
    assert (output / ".agents/skills/review/SKILL.md").exists()
    assert not (output / ".agents/skills/helper").exists()
    assert archive.is_file()
    _write(source / "scripts/common.py", "/home/operator/private")
    failed = runner.invoke(app, ["workspace", "export", str(source), "--dry-run", "--json"])
    assert failed.exit_code == 3
    assert "scripts/common.py" in json.loads(failed.stderr)["error"]["message"]
    assert "operator" not in failed.output


def test_dashboard_preview_directory_download_and_safety(source: Path, tmp_path: Path) -> None:
    service = DashboardService(state_root=tmp_path / "state")
    workspace_id = service.registry.register(source).workspace_id
    endpoint = f"/api/workspaces/{workspace_id}/export"
    output = tmp_path / "team"
    payload = {"output": str(output), "exclude": ["helper"]}
    with TestClient(create_app(service)) as client:
        denied = client.post(endpoint, json=payload, headers={"Origin": "https://outside.invalid"})
        assert denied.status_code == 403
        preview = client.post(endpoint + "/preview", json=payload)
        assert preview.status_code == 200 and preview.json()["safe"]
        assert not output.exists()
        result = client.post(endpoint, json=payload)
        assert result.json()["create"] == preview.json()["create"]
        assert (output / "AGENTS.md").exists()
        assert not (output / ".agents/skills/helper").exists()
        assert client.post(endpoint, json={}).status_code == 422
        download = client.post(endpoint + "/archive", json={"include": ["helper"]})
        assert download.headers["content-type"] == "application/gzip"
        assert "workspace.tar.gz" in download.headers["content-disposition"]
        with tarfile.open(fileobj=io.BytesIO(download.content), mode="r:gz") as archive:
            assert ".agents/skills/helper/SKILL.md" in archive.getnames()
            assert ".agents/skills/review/SKILL.md" not in archive.getnames()
        _write(source / "bin/doctor", "/Users/private/data")
        for suffix in ("", "/preview", "/archive"):
            blocked = client.post(endpoint + suffix, json={} if suffix == "/archive" else payload)
            assert blocked.status_code == 409
            assert "bin/doctor" in blocked.text and "/Users/" not in blocked.text
