"""The ``lumon agent`` lifecycle commands for Agent."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import signal
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated
from uuid import UUID

import typer

from lumon.agents.agent.config import (
    DEFAULT_AGENT_MODEL,
    DEFAULT_AGENT_REASONING_EFFORT,
    AgentConfig,
    AgentConfigStore,
    ObservabilityConfig,
)
from lumon.agents.agent.runner import agent_codex_environment, create_agent_runner
from lumon.agents.agent.service import AgentService
from lumon.agents.agent.session_store import resolve_database_path
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.errors import AgentConfigError, AgentRuntimeError, LumonError
from lumon.tools.codex import resolve_codex_binary
from lumon.tools.setup import inspect_lark_cli
from lumon.workspace.registry import UserStateLayout, WorkspaceRegistry

agent_app = typer.Typer(
    name="agent",
    help="Configure and run the local Agent.",
    no_args_is_help=True,
    add_completion=False,
)


@dataclass(frozen=True, slots=True)
class AgentDoctorCheck:
    """One safe Agent diagnostic."""

    name: str
    ok: bool
    detail: str
    required: bool = True


@dataclass(frozen=True, slots=True)
class AgentDoctorReport:
    """The complete Agent diagnostic report."""

    checks: tuple[AgentDoctorCheck, ...]

    @property
    def ok(self) -> bool:
        return all(check.ok for check in self.checks if check.required)

    def to_dict(self) -> dict[str, object]:
        return {"ok": self.ok, "checks": [asdict(check) for check in self.checks]}


@agent_app.command("configure")
def configure() -> None:
    """Interactively save Feishu and default Workspace settings for Agent."""

    store = AgentConfigStore()
    existing = _load_existing(store)
    app_id = typer.prompt("Feishu App ID", default=existing.feishu_app_id if existing else "")
    app_secret = typer.prompt("Feishu App Secret", hide_input=True, default="")
    if not app_secret.strip() and existing is not None:
        app_secret = existing.feishu_app_secret

    registry = WorkspaceRegistry()
    default_id = _prompt_workspace_id(registry, existing.default_workspace_id if existing else None)
    config = AgentConfig(
        enabled=True,
        default_workspace_id=default_id,
        agent_provider=existing.agent_provider if existing else "codex",
        agent_model=existing.agent_model if existing else DEFAULT_AGENT_MODEL,
        agent_reasoning_effort=(
            existing.agent_reasoning_effort if existing else DEFAULT_AGENT_REASONING_EFFORT
        ),
        scenario_overrides=existing.scenario_overrides if existing else {},
        feishu_app_id=app_id.strip(),
        feishu_app_secret=app_secret,
        observability=existing.observability if existing else ObservabilityConfig(),
    )
    try:
        store.save(config)
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc
    typer.echo(f"Agent configuration saved: {store.path}")
    typer.echo("App Secret stored with owner-only file permissions.")
    typer.echo(
        "Lark CLI is optional. Set it up to read quoted emails and Feishu documents. "
        "Check it with `lumon agent doctor`."
    )


@agent_app.command("doctor")
def doctor(
    json_output: Annotated[bool, typer.Option("--json", help="Render a JSON report.")] = False,
) -> None:
    """Check Agent configuration, dependencies, Agent CLI login, and Workspace."""

    report = _inspect_agent()
    if json_output:
        typer.echo(json.dumps(report.to_dict(), ensure_ascii=False, indent=2, sort_keys=True))
    else:
        for check in report.checks:
            marker = "ok" if check.ok else "fail" if check.required else "optional"
            typer.echo(f"[{marker}] {check.name}: {check.detail}")
    if not report.ok:
        raise typer.Exit(code=3)


@agent_app.command("start")
def start(
    background: Annotated[
        bool, typer.Option("--background", help="Run Agent as a detached local process.")
    ] = False,
    child: Annotated[
        bool, typer.Option("--child", hidden=True, help="Internal detached-process marker.")
    ] = False,
) -> None:
    """Start Agent's Feishu WebSocket listener."""

    try:
        if not child:
            _require_agent_login()
        if background and not child:
            _start_background()
            return
        typer.echo(
            "Warning: Agent runs requested Workspace actions in full-access mode.",
            err=True,
        )
        asyncio.run(_run_foreground())
    except KeyboardInterrupt:
        return
    except LumonError as exc:
        typer.echo(f"Error: {exc}", err=True)
        raise typer.Exit(code=exc.exit_code) from exc


@agent_app.command("codex-login")
def codex_login() -> None:
    """Sign in to Codex for the Feishu Agent."""

    codex_home = AgentConfigStore().codex_home
    try:
        environment = agent_codex_environment(codex_home)
        codex_home.mkdir(parents=True, mode=0o700, exist_ok=True)
        codex_home.chmod(0o700)
        result = subprocess.run([resolve_codex_binary(), "login"], env=environment, check=False)
    except (OSError, AgentConfigError) as exc:
        typer.echo(f"Unable to start Codex sign-in for Agent at {codex_home}.", err=True)
        raise typer.Exit(code=3) from exc
    if result.returncode:
        raise typer.Exit(code=result.returncode)


@agent_app.command("status")
def status(
    json_output: Annotated[bool, typer.Option("--json", help="Render JSON status.")] = False,
) -> None:
    """Show whether the local Agent process is running."""

    payload = _runtime_status()
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
    else:
        typer.echo(f"Status: {payload['status']}")
        if payload.get("pid") is not None:
            typer.echo(f"PID: {payload['pid']}")
        typer.echo(f"State: {payload['state_file']}")


@agent_app.command("stop")
def stop() -> None:
    """Stop the locally managed Agent process."""

    layout = UserStateLayout.from_root()
    pid_path, pid = _read_runtime_pid(layout.root)
    if pid is None:
        typer.echo("Agent is not running.")
        return
    if not _pid_is_running(pid):
        pid_path.unlink(missing_ok=True)
        _runtime_status_paths(layout.root)[0].unlink(missing_ok=True)
        _runtime_status_paths(layout.root)[1].unlink(missing_ok=True)
        typer.echo("Removed stale Agent runtime state.")
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError as exc:
        raise typer.BadParameter(f"Unable to stop Agent process {pid}: {exc}") from exc
    typer.echo(f"Stop requested for Agent (PID {pid}).")


def _inspect_agent() -> AgentDoctorReport:
    store = AgentConfigStore()
    checks: list[AgentDoctorCheck] = []
    config: AgentConfig | None = None
    try:
        config = store.load().for_scenario("agent")
    except AgentConfigError as exc:
        checks.append(AgentDoctorCheck("configuration", False, str(exc)))
    else:
        permission_ok = store.is_owner_only()
        checks.append(
            AgentDoctorCheck(
                "configuration",
                permission_ok,
                "configured with owner-only permissions"
                if permission_ok
                else "file mode must be 600",
            )
        )
        checks.append(
            AgentDoctorCheck(
                "agent_enabled",
                config.enabled,
                "enabled" if config.enabled else "disabled; run lumon agent configure",
            )
        )
        checks.append(
            AgentDoctorCheck(
                "agent_model",
                True,
                f"Codex model: {config.agent_model} "
                f"(reasoning effort: {config.agent_reasoning_effort})",
            )
        )
        checks.extend(_observability_checks(config))

    sdk_available = importlib.util.find_spec("lark_channel") is not None
    checks.append(
        AgentDoctorCheck(
            "feishu_sdk",
            sdk_available,
            "lark-channel-sdk available" if sdk_available else "lark-channel-sdk is unavailable",
        )
    )
    lark_cli = inspect_lark_cli()
    checks.append(
        AgentDoctorCheck(
            lark_cli.name,
            lark_cli.state == "ready",
            f"{lark_cli.state.replace('_', ' ')}: {lark_cli.action}"
            if lark_cli.action
            else "Local Lark CLI user sign-in is available.",
            required=lark_cli.required,
        )
    )

    try:
        runner = create_agent_runner(config, codex_home=store.codex_home)
    except AgentConfigError as exc:
        checks.append(AgentDoctorCheck("agent_cli", False, str(exc)))
        checks.append(
            AgentDoctorCheck("agent_login", False, "skipped until Agent CLI is available")
        )
    else:
        binary_ok = runner.is_available()
        checks.append(
            AgentDoctorCheck(
                "agent_cli",
                binary_ok,
                f"{runner.display_name} executable: {runner.executable}"
                if binary_ok
                else f"{runner.display_name} CLI not found: {runner.executable}",
            )
        )
        if binary_ok:
            login_ok = runner.is_authenticated()
            checks.append(
                AgentDoctorCheck(
                    "agent_login",
                    login_ok,
                    f"{runner.display_name} session is ready at {store.codex_home}"
                    if login_ok
                    else f"Sign in at {store.codex_home} with `lumon agent codex-login`.",
                )
            )
        else:
            checks.append(
                AgentDoctorCheck("agent_login", False, "skipped because Agent CLI is missing")
            )

    if config is not None:
        try:
            context = WorkspaceContextBuilder(config, WorkspaceRegistry())
            resolved = context.resolve_workspace()
        except LumonError as exc:
            checks.append(AgentDoctorCheck("default_workspace", False, str(exc)))
        else:
            checks.append(AgentDoctorCheck("default_workspace", True, str(resolved.path)))
    else:
        checks.append(
            AgentDoctorCheck("default_workspace", False, "skipped until Agent is configured")
        )

    state_layout = UserStateLayout.from_root()
    state_parent_ok = _parent_is_writable(state_layout.root)
    database_path = resolve_database_path(state_layout.root)
    checks.append(
        AgentDoctorCheck(
            "runtime_state",
            state_parent_ok,
            str(database_path) if state_parent_ok else f"not writable: {state_layout.root}",
        )
    )
    database_mode_ok = not database_path.exists() or _owner_only(database_path)
    checks.append(
        AgentDoctorCheck(
            "database_permissions",
            database_mode_ok,
            "owner-only permissions" if database_mode_ok else "agent.sqlite3 file mode must be 600",
        )
    )
    return AgentDoctorReport(tuple(checks))


def _require_agent_login() -> None:
    store = AgentConfigStore()
    config = store.load().for_scenario("agent")
    if not config.enabled:
        raise AgentConfigError("Agent is disabled. Enable it with `lumon agent configure`.")
    runner = create_agent_runner(config, codex_home=store.codex_home)
    if not runner.is_available():
        raise AgentConfigError(f"{runner.display_name} CLI not found: {runner.executable}")
    if not runner.is_authenticated():
        raise AgentConfigError("Sign in to the Agent profile with `lumon agent codex-login`.")


def _observability_checks(config: AgentConfig) -> list[AgentDoctorCheck]:
    settings = config.observability
    if not settings.enabled:
        return [AgentDoctorCheck("observability", True, "disabled")]

    sdk_available = importlib.util.find_spec("langfuse") is not None
    credentials_configured = bool(
        (os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip() or settings.public_key.strip())
        and (os.environ.get("LANGFUSE_SECRET_KEY", "").strip() or settings.secret_key.strip())
    )
    return [
        AgentDoctorCheck(
            "observability",
            True,
            f"Langfuse Cloud enabled: {settings.base_url}; "
            f"redacted content capture always enabled; sample rate {settings.sample_rate:g}",
        ),
        AgentDoctorCheck(
            "observability_sdk",
            sdk_available,
            "langfuse SDK available"
            if sdk_available
            else "langfuse SDK is not installed; reinstall Lumon",
        ),
        AgentDoctorCheck(
            "observability_credentials",
            credentials_configured,
            "Langfuse project credentials are configured"
            if credentials_configured
            else "LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are required",
        ),
    ]


def _load_existing(store: AgentConfigStore) -> AgentConfig | None:
    try:
        return store.load()
    except AgentConfigError:
        return None


def _prompt_workspace_id(registry: WorkspaceRegistry, existing: UUID | None) -> UUID | None:
    try:
        workspaces = registry.list()
    except LumonError as exc:
        typer.echo(f"Warning: unable to list Workspaces: {exc}", err=True)
        workspaces = ()
    if len(workspaces) == 1 and existing is None:
        return workspaces[0].workspace_id
    if len(workspaces) > 1:
        typer.echo("Known Workspaces:")
        for workspace in workspaces:
            typer.echo(f"  {workspace.workspace_id}  {workspace.name}  {workspace.path}")
    default = str(existing) if existing else ""
    raw = typer.prompt("Default Workspace ID (optional)", default=default, show_default=False)
    if not raw.strip():
        return None
    try:
        return UUID(raw.strip())
    except ValueError as exc:
        raise typer.BadParameter("Default Workspace ID must be a UUID.") from exc


async def _run_foreground() -> None:
    service = AgentService()
    pid = os.getpid()
    layout = UserStateLayout.from_root()
    _, existing_pid = _read_runtime_pid(layout.root)
    if existing_pid is not None and existing_pid != pid and _pid_is_running(existing_pid):
        raise AgentRuntimeError(f"Agent is already running (PID {existing_pid}).")
    pid_path = layout.root / "agent.pid"
    _remove_legacy_runtime_files(layout.root)
    _write_runtime_state("running", pid)
    pid_path.write_text(str(pid) + "\n", encoding="utf-8")
    pid_path.chmod(0o600)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for value in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(value, stop_event.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        service_task = asyncio.create_task(service.run_forever())
        stop_task = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait(
                (service_task, stop_task), return_when=asyncio.FIRST_COMPLETED
            )
            if service_task in done:
                await service_task
            else:
                await service.stop()
                await service_task
        finally:
            stop_task.cancel()
            await asyncio.gather(stop_task, return_exceptions=True)
    finally:
        if _read_pid(pid_path) == pid:
            pid_path.unlink(missing_ok=True)
            _write_runtime_state("stopped", None)


def _start_background() -> None:
    layout = UserStateLayout.from_root()
    _, current = _read_runtime_pid(layout.root)
    if current is not None and _pid_is_running(current):
        raise typer.BadParameter(f"Agent is already running (PID {current}).")
    pid_path = layout.root / "agent.pid"
    _remove_legacy_runtime_files(layout.root)
    try:
        layout.root.mkdir(parents=True, exist_ok=True)
        layout.root.chmod(0o700)
        process = subprocess.Popen(
            [sys.executable, "-m", "lumon", "agent", "start", "--child"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        pid_path.write_text(str(process.pid) + "\n", encoding="utf-8")
        pid_path.chmod(0o600)
        _write_runtime_state("running", process.pid)
    except OSError as exc:
        raise AgentRuntimeError("Unable to start Agent in the background.") from exc
    typer.echo(f"Agent started in background (PID {process.pid}).")


def _write_runtime_state(status: str, pid: int | None) -> None:
    layout = UserStateLayout.from_root()
    layout.root.mkdir(parents=True, exist_ok=True)
    layout.root.chmod(0o700)
    path = layout.root / "agent.status.json"
    (layout.root / "mark-agent.status.json").unlink(missing_ok=True)
    path.write_text(
        json.dumps({"status": status, "pid": pid}, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    path.chmod(0o600)


def _runtime_status() -> dict[str, object]:
    layout = UserStateLayout.from_root()
    pid_path, pid = _read_runtime_pid(layout.root)
    running = pid is not None and _pid_is_running(pid)
    if not running and pid is not None:
        pid_path.unlink(missing_ok=True)
        _remove_runtime_files(layout.root)
    return {
        "status": "running" if running else "stopped",
        "pid": pid if running else None,
        "state_file": str(layout.root / "agent.status.json"),
    }


def _read_runtime_pid(root: Path) -> tuple[Path, int | None]:
    for path in (root / "agent.pid", root / "mark-agent.pid"):
        pid = _read_pid(path)
        if pid is not None:
            return path, pid
    return root / "agent.pid", None


def _runtime_status_paths(root: Path) -> tuple[Path, Path]:
    return root / "agent.status.json", root / "mark-agent.status.json"


def _remove_runtime_files(root: Path) -> None:
    for path in (root / "agent.pid", root / "mark-agent.pid", *_runtime_status_paths(root)):
        path.unlink(missing_ok=True)


def _remove_legacy_runtime_files(root: Path) -> None:
    for path in (root / "mark-agent.pid", root / "mark-agent.status.json"):
        path.unlink(missing_ok=True)


def _read_pid(path: Path) -> int | None:
    try:
        value = path.read_text(encoding="utf-8").strip()
        pid = int(value)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return pid if pid > 0 else None


def _pid_is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parent_is_writable(path: Path) -> bool:
    current = path
    while not current.exists() and current != current.parent:
        current = current.parent
    return current.is_dir() and os.access(current, os.W_OK)


def _owner_only(path: Path) -> bool:
    try:
        return path.stat().st_mode & 0o777 == 0o600
    except OSError:
        return False
