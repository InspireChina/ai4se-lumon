"""Run bounded Auto Test turns through the signed-in Codex CLI."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tomllib
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, cast

from pydantic import ValidationError

from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.runner import agent_codex_environment
from lumon.auto_test.config import IDENTIFIER_PATTERN
from lumon.auto_test.diagnostics import RunLog
from lumon.auto_test.execution import ExecutionTurn
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.isolation import ChromiumHost
from lumon.auto_test.process import build_environment
from lumon.auto_test.prompts import render_prompt
from lumon.errors import LumonError, PreflightError
from lumon.tools.codex import CodexTool
from lumon.tools.codex_mcp import CodexMcpManager
from lumon.tools.codex_rpc import CodexRpc, CodexRpcError

if TYPE_CHECKING:
    from lumon.auto_test.story import StoryAgent

ComputerHost = IosHost | ChromiumHost
COMPUTER_USE_SERVER = "computer-use"
_COMPUTER_UNRESPONSIVE_SECONDS = 90
_MAX_RECONNECTIONS = 2
_COMPUTER_USE_CLIENT = Path(
    "Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/"
    "Contents/MacOS/SkyComputerUseClient"
)
_COMPUTER_USE_UNAVAILABLE = "Set up Codex Computer Use on the Auto Test worker."


class ComputerUseUnavailable(PreflightError):
    """Native Computer Use was unavailable before the model turn started."""


# Only the Story thread needs a local shell. Tool transports stay read-only.
_CONFIG = (
    "features.apps=false",
    "features.plugins=false",
    "features.multi_agent=false",
    "features.multi_agent_v2=false",
    "features.image_generation=false",
    "features.code_mode=false",
    "features.skill_mcp_dependency_install=false",
    'web_search="disabled"',
)


@dataclass(frozen=True, slots=True)
class AutoTestTool:
    name: str
    description: str
    input_schema: dict[str, object]
    handle: Callable[[object], Awaitable[dict[str, str]]]
    max_calls: int | None


@dataclass(slots=True)
class ComputerUseRecovery:
    """One application attempt. Keep the story alive when its tool transport stalls."""

    reconnect: Callable[[], Awaitable[None]]
    log: RunLog | None
    reconnections: int = 0
    needs_screen: bool = False
    uncertain_action: bool = False
    check_target: Callable[[], Awaitable[None]] | None = None

    def restriction(self, tool: str) -> str | None:
        if tool == f"{COMPUTER_USE_SERVER}/get_app_state":
            return None
        if self.needs_screen:
            return render_prompt("tools.need_screen")
        return None

    def note(self, message: str) -> None:
        if self.log is not None:
            self.log.append(f"Computer Use · {message}\n")


class CommandEvidence:
    """Track the last viewed image and short output fingerprints for one checkpoint."""

    def __init__(self) -> None:
        self._lines: set[bytes] = set()
        self.last_image: str | None = None

    def record(self, item: Mapping[str, object]) -> None:
        # A later shell command can change the UI even if the command fails.
        self.last_image = None
        if item.get("type") == "imageView":
            path = item.get("path")
            if isinstance(path, str):
                self.last_image = path
            return
        if item.get("status") != "completed" or item.get("exitCode") != 0:
            return
        output = item.get("aggregatedOutput")
        if not isinstance(output, str):
            return
        for line in output[:65536].splitlines():
            if len(self._lines) >= 4096:
                break
            if line.strip() and len(line) <= 500:
                self._lines.add(hashlib.sha256(line.strip().encode()).digest())

    def contains(self, line: str) -> bool:
        return hashlib.sha256(line.strip().encode()).digest() in self._lines


class CodexTestRunner:
    def __init__(self, cli: CodexTool) -> None:
        self.cli = cli
        self.story: StoryAgent | None = None

    async def require_ready(self) -> None:
        if not self.cli.is_available():
            raise PreflightError("Install the Codex CLI on the Auto Test worker.")
        if not await asyncio.to_thread(self.cli.is_authenticated):
            raise PreflightError("Sign in to the Lumon Agent with `lumon agent codex-login`.")

    async def turn(
        self,
        prompt: str,
        tool: AutoTestTool,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float | None,
    ) -> str:
        async with self.session() as session:
            return await session.turn(
                prompt,
                tool,
                output_schema,
                instructions=instructions,
                timeout=timeout,
            )

    async def available_mcp_servers(self, workspace: Path) -> tuple[str, ...]:
        if not self.cli.is_available():
            return ()
        configs = await self._workspace_mcp_configs(workspace)
        return tuple(
            sorted(name for name, config in configs.items() if _qa_mcp_config(name, config))
        )

    async def require_computer_use(self, workspace: Path, host: ComputerHost) -> None:
        if not self.cli.is_available():
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)
        async with self.session(computer_use=host, workspace=workspace) as session:
            await session.check_computer_use()
            if isinstance(host, ChromiumHost):
                await session.verify_computer_screen(host)

    async def _workspace_mcp_configs(self, workspace: Path) -> dict[str, dict[str, object]]:
        environment = build_environment()
        profile = self.cli.environment or os.environ
        for key in ("CODEX_HOME", "CODEX_SQLITE_HOME"):
            if location := profile.get(key):
                environment[key] = location
        manager = CodexMcpManager(self.cli.binary, environment=environment)
        return await manager.configured_servers(workspace)

    @asynccontextmanager
    async def session(
        self,
        *,
        allowed_mcp_servers: tuple[str, ...] = (),
        workspace: Path | None = None,
        computer_use: ComputerHost | None = None,
    ) -> AsyncGenerator[CodexTestSession]:
        configs = None
        if workspace is not None and (allowed_mcp_servers or computer_use):
            try:
                configs = await self._workspace_mcp_configs(workspace)
            except LumonError:
                if allowed_mcp_servers:
                    raise
                # The worker can use its local native helper without a workspace catalog.
        with TemporaryDirectory(prefix="lumon-auto-test-codex-") as directory:
            session = CodexTestSession(
                self.cli,
                Path(directory).resolve(),
                allowed_mcp_servers=allowed_mcp_servers,
                workspace_mcp_configs=configs,
                workspace=workspace,
                computer_use=computer_use,
            )
            session.story = self.story
            try:
                yield session
            finally:
                await session.close()


class CodexTestSession:
    def __init__(
        self,
        cli: CodexTool,
        scratch: Path,
        *,
        allowed_mcp_servers: tuple[str, ...] = (),
        workspace_mcp_configs: dict[str, dict[str, object]] | None = None,
        workspace: Path | None = None,
        computer_use: ComputerHost | None = None,
        shell: bool = False,
    ) -> None:
        self.cli = cli
        self.story: StoryAgent | None = None
        self.scratch = scratch
        self.thread_id: str | None = None
        self.tool_name: str | None = None
        self.turn_completed = False
        self.allowed_mcp_servers = allowed_mcp_servers
        self.workspace_mcp_configs = workspace_mcp_configs
        self.workspace = workspace
        self.computer_use = computer_use
        self._app_access: dict[str, object] | None = None
        self._threads: set[str] = set()
        self.recovery: ComputerUseRecovery | None = None
        self.shell = shell
        self.commands = CommandEvidence()
        self._mcp_tools: dict[str, frozenset[str]] = {}
        self.successful_mcp_servers: set[str] = set()
        self._reference_hashes: set[bytes] = set()
        self.rpc = self._new_rpc()

    def _new_rpc(self) -> CodexRpc:
        return CodexRpc(
            allow_tool_calls=True,
            approve_elicitation=self._approve_elicitation
            if self.computer_use is not None
            else None,
        )

    def _approve_elicitation(self, params: Mapping[str, object]) -> bool:
        if self.computer_use is None:
            return False
        schema = _fields(params.get("requestedSchema"))
        thread = params.get("threadId")
        return (
            params.get("serverName") == COMPUTER_USE_SERVER
            and params.get("mode") == "form"
            and params.get("environmentId") is None
            and isinstance(thread, str)
            and thread in self._threads
            and not _fields(schema.get("properties"))
        )

    def observed_reference(self, reference: str) -> bool:
        return hashlib.sha256(reference.encode()).digest() in self._reference_hashes

    async def close(self) -> None:
        await self.rpc.close(
            kill_tools=self.shell
            or self.computer_use is not None
            or bool(self.allowed_mcp_servers)
            or not self.turn_completed
        )

    async def check_computer_use(self) -> None:
        try:
            thread = await self._thread(None, "")
            tools = await self._server_tools(thread, COMPUTER_USE_SERVER)
        except (CodexRpcError, OSError, TimeoutError) as exc:
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE) from exc
        required = {"get_app_state", "click", "type_text", "scroll"}
        if isinstance(self.computer_use, ChromiumHost):
            required.add("press_key")
        if not required <= tools.keys():
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)

    async def verify_computer_screen(self, host: ChromiumHost) -> None:
        try:
            thread = await self._thread(None, "")
            response = await self.rpc.request(
                "mcpServer/tool/call",
                {
                    "threadId": thread,
                    "server": COMPUTER_USE_SERVER,
                    "tool": "get_app_state",
                    "arguments": {"app": host.target},
                },
                timeout=_COMPUTER_UNRESPONSIVE_SECONDS,
            )
        except (CodexRpcError, OSError, TimeoutError) as exc:
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE) from exc
        if response.get("isError") or not _computer_image(response.get("content")):
            raise PreflightError(
                "Computer Use cannot inspect the Chromium window. Grant Screen Recording and "
                "Accessibility permissions for Codex Computer Use."
            )

    async def turn(
        self,
        prompt: str,
        tool: AutoTestTool | None,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float | None,
        execution: ExecutionTurn | None = None,
    ) -> str:
        self.turn_completed = False
        self.commands = CommandEvidence()
        self.successful_mcp_servers.clear()
        self._reference_hashes.clear()
        try:
            async with asyncio.timeout(timeout):
                if self.story is not None:
                    return await self.story.turn(
                        self, prompt, tool, output_schema, instructions, timeout
                    )
                if self.recovery is not None:
                    raise PreflightError("Scoped UI tools require an Auto Test story.")
                thread_id = await self._thread(tool, instructions)
                if execution is not None:
                    return await self._checkpoint(execution, thread_id, tool, prompt, output_schema)
                turn_id = await self._start_turn(thread_id, prompt, output_schema)
                try:
                    result = await self._read_turn(thread_id, turn_id, tool)
                    self.turn_completed = True
                    return result
                finally:
                    if not self.turn_completed:
                        await self.interrupt(thread_id, turn_id)
        except TimeoutError as exc:
            raise PreflightError("Codex timed out during Auto Test.") from exc
        except ValidationError as exc:
            raise PreflightError("Codex returned invalid Auto Test tool input.") from exc
        except (CodexRpcError, OSError) as exc:
            raise PreflightError(
                "Codex CLI could not complete Auto Test. Check the Agent login and CLI version."
            ) from exc

    async def _start_turn(self, thread_id: str, prompt: str, schema: dict[str, object]) -> str:
        started = await self.rpc.request(
            "turn/start",
            {
                "threadId": thread_id,
                "input": [{"type": "text", "text": prompt}],
                "effort": self.cli.reasoning_effort,
                "outputSchema": _strict_output_schema(schema),
            },
        )
        return _id(started.get("turn"))

    async def interrupt(self, thread_id: str, turn_id: str) -> None:
        with suppress(CodexRpcError, OSError, TimeoutError):
            await self.rpc.request(
                "turn/interrupt", {"threadId": thread_id, "turnId": turn_id}, timeout=5
            )

    async def _read_turn(
        self,
        thread_id: str,
        turn_id: str,
        tool: AutoTestTool | None,
        execution: ExecutionTurn | None = None,
    ) -> str:
        return await _finish_turn(
            self.rpc,
            thread_id,
            turn_id,
            tool,
            self._mcp_tools,
            self.successful_mcp_servers,
            reference_hashes=self._reference_hashes,
            computer_use=self.computer_use,
            commands=self.commands,
            execution=execution,
        )

    async def _checkpoint(
        self,
        execution: ExecutionTurn,
        thread_id: str,
        tool: AutoTestTool | None,
        prompt: str,
        schema: dict[str, object],
    ) -> str:
        task = execution.checkpoint(prompt, schema)
        received = False
        try:
            if execution.turn_id is None:
                acknowledgement: dict[str, object] = {
                    "additionalProperties": False,
                    "type": "object",
                    "properties": {"finished": {"type": "boolean", "enum": [True]}},
                }
                execution.turn_id = await self._start_turn(
                    thread_id,
                    render_prompt("execution.start", checkpoint=task),
                    acknowledgement,
                )
            else:
                await execution.resume(self.rpc, task)
            result = await self._read_turn(thread_id, execution.turn_id, tool, execution)
            received = True
            return result
        finally:
            if not received:
                execution.failed = True
                if execution.turn_id:
                    await self.interrupt(thread_id, execution.turn_id)

    async def finish_execution(self, execution: ExecutionTurn) -> None:
        assert execution.turn_id and self.thread_id
        try:
            async with asyncio.timeout(60):
                await execution.resume(self.rpc, render_prompt("execution.done"))
                reply = await self._read_turn(self.thread_id, execution.turn_id, None)
                if json.loads(reply) != {"finished": True}:
                    raise PreflightError("Invalid Auto Test execution acknowledgement.")
                self.turn_completed = True
        except (CodexRpcError, OSError, ValueError) as exc:
            raise PreflightError("Could not finish the Auto Test execution turn.") from exc

    async def scoped_tools(self) -> tuple[AutoTestTool, ...]:
        """Open a tool transport only. No model turn runs on this privileged connection."""
        if not self.allowed_mcp_servers and self.computer_use is None:
            return ()
        thread = await self._thread(None, "")
        servers = (COMPUTER_USE_SERVER,) if self.computer_use else self.allowed_mcp_servers
        tools: list[AutoTestTool] = []
        for server in servers:
            if not self.computer_use and server not in self._mcp_tools:
                continue
            for name, descriptor in (await self._server_tools(thread, server)).items():
                if self.computer_use:
                    if isinstance(self.computer_use, ChromiumHost) and name == "list_apps":
                        continue
                    if name not in {
                        "get_app_state",
                        "click",
                        "type_text",
                        "scroll",
                        "press_key",
                        "drag",
                        "move",
                        "list_apps",
                    }:
                        continue
                elif (
                    name not in self._mcp_tools[server]
                    or _fields(_fields(descriptor).get("annotations")).get("readOnlyHint")
                    is not True
                ):
                    continue
                tools.append(self._scoped_tool(thread, server, name, _fields(descriptor)))
        if not tools:
            raise PreflightError("No approved tool is available for this observation.")
        return tuple(tools)

    def _scoped_tool(
        self, thread: str, server: str, name: str, descriptor: dict[str, object]
    ) -> AutoTestTool:
        async def call(arguments: object) -> dict[str, str]:
            # A reconnect replaces the helper thread, not the story or its tool catalog.
            params = {
                "threadId": self.thread_id or thread,
                "server": server,
                "tool": name,
                "arguments": arguments,
            }
            # Check scope before dispatch, including the host app on Computer Use calls.
            self._record_call(params)
            if self.recovery is not None and server == COMPUTER_USE_SERVER:
                if self.recovery.check_target:
                    await self.recovery.check_target()
                response = await self._computer_request(self.recovery, name, params)
                if self.recovery.check_target:
                    await self.recovery.check_target()
                if response is None:
                    if name == "get_app_state":
                        return {
                            "type": "inputText",
                            "text": render_prompt("tools.reconnected"),
                        }
                    return {
                        "type": "inputText",
                        "text": render_prompt("tools.uncertain", tool=name),
                    }
            else:
                response = await self.rpc.request("mcpServer/tool/call", params)
            self._record_call({**params, "status": "completed", "result": response})
            return self._tool_output(name, response)

        return AutoTestTool(
            f"{server}/{name}",
            str(descriptor.get("description", ""))[:500],
            _fields(descriptor.get("inputSchema")),
            call,
            None,
        )

    def _tool_output(self, name: str, response: dict[str, object]) -> dict[str, str]:
        content = response.get("content")
        if self.computer_use and not response.get("isError"):
            if image := _computer_image(content):
                if self.recovery and name == "get_app_state":
                    self.recovery.needs_screen = False
                return {"type": "inputImage", "imageUrl": image}
        if isinstance(self.computer_use, ChromiumHost):
            # Only images are evidence. Never forward an accessibility dump or form values.
            if self.recovery:
                self.recovery.needs_screen = True
            return {
                "type": "inputText",
                "text": render_prompt("tools.no_image"),
            }
        payload = response.get("structuredContent") or response.get("content")
        report = {"isError": response.get("isError") is True, "content": payload}
        text = json.dumps(report, ensure_ascii=False)[:65536]
        if self.story is not None:
            text = self.story.redact(text)
        return {"type": "inputText", "text": text}

    async def _computer_request(
        self, recovery: ComputerUseRecovery, name: str, params: dict[str, object]
    ) -> dict[str, object] | None:
        started = asyncio.get_running_loop().time()
        try:
            response = await self.rpc.request(
                "mcpServer/tool/call", params, timeout=_COMPUTER_UNRESPONSIVE_SECONDS
            )
        except TimeoutError:
            recovery.note(f"{name} did not respond in {_COMPUTER_UNRESPONSIVE_SECONDS}s")
        except (CodexRpcError, OSError) as exc:
            if isinstance(exc, CodexRpcError) and exc.code is not None:
                raise
            recovery.note(f"{name} lost the Computer Use connection")
        else:
            elapsed = asyncio.get_running_loop().time() - started
            state = "error" if response.get("isError") else "returned"
            recovery.note(f"{name} {state} in {elapsed:.1f}s")
            failed_screen = name == "get_app_state" and response.get("isError")
            if not failed_screen or not isinstance(self.computer_use, ChromiumHost):
                return response
        await self._recover_computer(recovery, name)
        return None

    async def _recover_computer(self, recovery: ComputerUseRecovery, name: str) -> None:
        if recovery.reconnections >= _MAX_RECONNECTIONS:
            raise PreflightError("Computer Use stopped responding after two reconnections.")
        recovery.reconnections += 1
        recovery.needs_screen = True
        if name not in {"list_apps", "get_app_state"}:
            recovery.uncertain_action = True
        self.successful_mcp_servers.clear()
        # Stop the old helper before reconnecting. A lost reply does not undo a click.
        await self.rpc.close()
        self.rpc = self._new_rpc()
        self.thread_id = None
        try:
            await recovery.reconnect()
            thread = await self._thread(None, "")
            tools = await self._server_tools(thread, COMPUTER_USE_SERVER)
            if "get_app_state" not in tools:
                raise PreflightError("Computer Use cannot inspect the reconnected application.")
        except (TimeoutError, CodexRpcError, OSError) as exc:
            raise PreflightError("Computer Use could not reconnect to the application.") from exc
        recovery.note(f"Reconnected to the same application ({recovery.reconnections})")

    def _record_call(self, item: dict[str, object]) -> None:
        _record_mcp_call(
            item,
            self._mcp_tools,
            self.successful_mcp_servers,
            reference_hashes=self._reference_hashes,
            computer_use=self.computer_use,
        )

    async def _thread(self, tool: AutoTestTool | None, instructions: str) -> str:
        tool_name = tool.name if tool is not None else None
        if self.thread_id is None:
            environment = {
                name: value
                for name, value in (self.cli.environment or build_environment()).items()
                if not name.startswith("LUMON_QA_")
            }
            config = _CONFIG if self.computer_use else (*_CONFIG, "features.computer_use=false")
            config = (
                *config,
                "features.shell_tool=true" if self.shell else "features.shell_tool=false",
            )
            await self.rpc.start(self.cli.binary, self.scratch, environment, config=config)
            self.thread_id = await self._start_thread(tool, instructions)
            self.tool_name = tool_name
        if tool_name != self.tool_name:
            raise PreflightError("The Auto Test tool cannot change during a Codex session.")
        return self.thread_id

    async def _start_thread(self, tool: AutoTestTool | None, instructions: str) -> str:
        await self.rpc.initialize(experimental=True)
        settings = await self.rpc.request("config/read", {"cwd": str(self.scratch)})
        config = _fields(settings.get("config"))
        if not config:
            raise CodexRpcError()
        if self.computer_use and _fields(config.get("features")).get("computer_use") is False:
            raise PreflightError("Codex Computer Use is disabled on the Auto Test worker.")
        if self.computer_use:
            self._app_access = _computer_app_access(
                _fields(config.get("computer_use")), self.computer_use
            )
        servers = await self._thread_servers(_fields(config.get("mcp_servers")))
        return await self._open_thread(servers, instructions, tool)

    async def _thread_servers(self, servers: dict[str, object]) -> dict[str, dict[str, object]]:
        # Workspace-only servers are absent from this worker. A disable override without an
        # inherited transport is invalid on the app server.
        workspace = (
            self.workspace_mcp_configs if self.workspace_mcp_configs is not None else servers
        )
        disabled: dict[str, dict[str, object]] = {name: {"enabled": False} for name in servers}
        approved = await self._approved_read_only_servers(disabled, servers, workspace)
        if self.computer_use:
            inherited = _fields(servers.get(COMPUTER_USE_SERVER))
            native = await self._native_server(disabled, inherited, workspace)
            approved[COMPUTER_USE_SERVER] = native
        return {**disabled, **approved}

    async def _approved_read_only_servers(
        self,
        disabled: dict[str, dict[str, object]],
        inherited: Mapping[str, object],
        workspace: Mapping[str, object],
    ) -> dict[str, dict[str, object]]:
        if not self.allowed_mcp_servers:
            return {}
        candidates = _approved_mcp_configs(inherited, workspace, self.allowed_mcp_servers)
        if not candidates:
            raise PreflightError("No eligible Workspace MCP server is available.")
        # Discover tools without starting a model turn on the discovery thread.
        probe = await self._open_thread({**disabled, **candidates}, "", None)
        for name in candidates:
            if tools := await self._read_only_tools(probe, name):
                self._mcp_tools[name] = tools
        if not self._mcp_tools:
            raise PreflightError("No MCP tool reports read-only access.")
        return {
            name: {
                **candidates[name],
                "enabled_tools": sorted(tools),
                "default_tools_approval_mode": "writes",
                "tools": {tool_name: {"approval_mode": "writes"} for tool_name in tools},
            }
            for name, tools in self._mcp_tools.items()
        }

    async def _native_server(
        self,
        disabled: dict[str, dict[str, object]],
        inherited: dict[str, object],
        workspace: Mapping[str, object],
    ) -> dict[str, object]:
        if any(inherited.get(key) for key in ("url", "env", "env_vars", "http_headers_helper")):
            raise PreflightError("The inherited computer-use MCP configuration is not local.")
        if inherited.get("environment_id") not in (None, "local"):
            raise PreflightError("Computer Use must run on the Auto Test worker.")
        cli_home = (self.cli.environment or {}).get("CODEX_HOME") or os.environ.get("CODEX_HOME")
        native = _computer_use_config(
            inherited, _fields(workspace.get(COMPUTER_USE_SERVER)), cli_home, self.workspace
        )
        if "enabled_tools" in inherited:
            # The thread override cannot remove an inherited allow list. Discover the full
            # catalog under a fresh name without starting a model turn.
            probe_name = "lumon-computer-use-probe"
            while probe_name in disabled:
                probe_name += "-"
            probe = await self._open_thread({**disabled, probe_name: native}, "", None)
            tools = await self._server_tools(probe, probe_name)
            if not tools:
                raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)
            native["enabled_tools"] = sorted(tools)
        return native

    async def _open_thread(
        self,
        servers: dict[str, dict[str, object]],
        instructions: str,
        tool: AutoTestTool | None,
    ) -> str:
        config: dict[str, object] = {"mcp_servers": servers}
        if self._app_access is not None:
            config["computer_use"] = self._app_access
        approval_policy: object = (
            {
                "granular": {
                    "mcp_elicitations": True,
                    "rules": False,
                    "sandbox_approval": False,
                }
            }
            if self.computer_use is not None
            else "never"
        )
        params: dict[str, object] = {
            "cwd": str(self.scratch),
            "model": self.cli.model,
            "approvalPolicy": approval_policy,
            "sandbox": "workspace-write" if self.shell else "read-only",
            "developerInstructions": instructions,
            "config": config,
            "ephemeral": True,
        }
        if self.shell:
            config["sandbox_workspace_write"] = {
                "network_access": True,
                "exclude_tmpdir_env_var": True,
                "exclude_slash_tmp": True,
            }
        else:
            params["environments"] = []
        if tool is not None:
            params["dynamicTools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.input_schema,
                }
            ]
        started = await self.rpc.request("thread/start", params)
        thread_id = _id(started.get("thread"))
        self._threads.add(thread_id)
        return thread_id

    async def _read_only_tools(self, thread_id: str, name: str) -> frozenset[str]:
        return frozenset(
            tool_name
            for tool_name, tool in (await self._server_tools(thread_id, name)).items()
            if _fields(_fields(tool).get("annotations")).get("readOnlyHint") is True
        )

    async def _server_tools(self, thread_id: str, name: str) -> dict[str, object]:
        response = await self.rpc.request(
            "mcpServerStatus/list",
            {"threadId": thread_id, "serverName": name, "detail": "toolsAndAuthOnly", "limit": 1},
        )
        data = response.get("data")
        items = cast(list[object], data) if isinstance(data, list) else []
        if len(items) != 1:
            return {}
        server = _fields(items[0])
        if server.get("name") != name or server.get("toolsError"):
            return {}
        return {
            tool: descriptor
            for descriptor in _fields(server.get("tools")).values()
            if isinstance(tool := _fields(descriptor).get("name"), str) and tool
        }


def _computer_image(content: object) -> str | None:
    if not isinstance(content, list):
        return None
    for item in cast(list[object], content):
        block = _fields(item)
        mime, image = block.get("mimeType"), block.get("data")
        if block.get("type") != "image" or mime not in ("image/png", "image/jpeg"):
            continue
        if isinstance(image, str) and image:
            return f"data:{mime};base64,{image}"
    return None


def _qa_mcp_config(name: str, config: dict[str, object]) -> bool:
    if (
        name.casefold() == COMPUTER_USE_SERVER
        or not re.fullmatch(IDENTIFIER_PATTERN, name)
        or config.get("enabled") is False
    ):
        return False
    if not any(
        isinstance(transport, str) and transport.strip()
        for transport in (config.get("command"), config.get("url"))
    ):
        return False
    # The worker's Codex and its servers must never receive browser login variables.
    return "LUMON_QA_" not in json.dumps(config).upper()


def _computer_use_config(
    inherited: dict[str, object],
    workspace: dict[str, object],
    codex_home: str | None,
    workspace_path: Path | None,
) -> dict[str, object]:
    desktop = Path.home() / ".codex"
    worker = Path(codex_home).expanduser() if codex_home else desktop
    homes = tuple(dict.fromkeys((worker, desktop)))
    locations = tuple(base for home in homes for base in (home / COMPUTER_USE_SERVER, home))
    if resolved := _native_client(inherited, locations):
        return resolved
    workspace_locations = (workspace_path, *locations) if workspace_path else locations
    if resolved := _native_client(workspace, workspace_locations):
        return resolved
    for home in homes:
        try:
            with (home / "config.toml").open("rb") as stream:
                config = _fields(tomllib.load(stream).get("mcp_servers"))
        except (OSError, ValueError):
            continue
        if resolved := _native_client(
            _fields(config.get(COMPUTER_USE_SERVER)), (home / COMPUTER_USE_SERVER, home)
        ):
            return resolved
    if resolved := _native_client({"command": str(_COMPUTER_USE_CLIENT)}, locations):
        return resolved
    raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)


def _native_client(
    config: dict[str, object], locations: tuple[Path, ...]
) -> dict[str, object] | None:
    executable = config.get("command")
    cwd = config.get("cwd") or "."
    if not isinstance(executable, str) or not isinstance(cwd, str) or not executable:
        return None
    for base in locations:
        try:
            directory = (base / Path(cwd).expanduser()).resolve(strict=True)
            command = (directory / Path(executable).expanduser()).resolve(strict=True)
            if (
                directory.is_dir()
                and command.parts[-len(_COMPUTER_USE_CLIENT.parts) :] == _COMPUTER_USE_CLIENT.parts
                and command.is_file()
                and os.access(command, os.X_OK)
            ):
                return {
                    "command": str(command),
                    "cwd": str(directory),
                    "args": ["mcp"],
                    "enabled": True,
                    "required": True,
                    "disabled_tools": [],
                    "omit_tools_from": [],
                    "supports_parallel_tool_calls": False,
                }
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def _computer_app_access(inherited: dict[str, object], host: ComputerHost) -> dict[str, object]:
    apps = _fields(_fields(inherited.get("macos")).get("bundle_ids"))
    if apps.get(host.value, inherited.get("default_app_access", "allow")) != "allow":
        raise PreflightError(f"Computer Use access to {host.names[0]} is not allowed.")
    return {
        "default_app_access": "deny",
        "macos": {
            "bundle_ids": {
                **dict.fromkeys(apps, "deny"),
                host.value: "allow",
            }
        },
    }


def _approved_mcp_configs(
    inherited: Mapping[str, object], workspace: Mapping[str, object], allowed: tuple[str, ...]
) -> dict[str, dict[str, object]]:
    candidates: dict[str, dict[str, object]] = {}
    for name in allowed:
        config = _fields(workspace.get(name))
        if not _qa_mcp_config(name, config):
            continue
        # Conflicting definitions can merge transport or authorization settings.
        if name in inherited and inherited[name] != config:
            continue
        candidates[name] = config
    return candidates


def agent_test_runner(config: AgentConfig, codex_home: Path) -> CodexTestRunner:
    agent_environment = agent_codex_environment(codex_home)
    environment = build_environment()
    for key in ("CODEX_HOME", "CODEX_SQLITE_HOME"):
        environment[key] = agent_environment[key]
    return CodexTestRunner(
        CodexTool(
            environment=environment,
            model=config.agent_model,
            reasoning_effort=config.agent_reasoning_effort,
        )
    )


async def _finish_turn(
    rpc: CodexRpc,
    thread_id: str,
    turn_id: str,
    tool: AutoTestTool | None,
    mcp_tools: dict[str, frozenset[str]],
    successful_mcp_servers: set[str],
    *,
    reference_hashes: set[bytes],
    computer_use: ComputerHost | None,
    commands: CommandEvidence,
    execution: ExecutionTurn | None = None,
) -> str:
    calls: set[str] = execution.calls if execution else set()
    final_text = ""
    while True:
        message = await rpc.notifications.get()
        method = message.get("method")
        if method == "lumon/closed":
            raise CodexRpcError()
        params = _fields(message.get("params"))
        if method == "item/tool/call":
            if tool is None:
                raise PreflightError("Codex requested an unavailable Auto Test tool.")
            submitted = await _handle_call(
                rpc, message.get("id"), params, thread_id, turn_id, tool, calls, execution
            )
            if submitted is not None:
                return submitted
            continue
        if params.get("threadId") != thread_id:
            continue
        if method == "item/completed" and params.get("turnId") == turn_id:
            item = _fields(params.get("item"))
            if item.get("type") in ("commandExecution", "imageView"):
                commands.record(item)
                continue
            text = _read_completed_item(
                item,
                mcp_tools,
                successful_mcp_servers,
                reference_hashes=reference_hashes,
                computer_use=computer_use,
            )
            if text is not None:
                final_text = text
        if method == "turn/completed":
            turn = _fields(params.get("turn"))
            if turn.get("id") != turn_id:
                continue
            if execution is not None:
                raise PreflightError("Codex ended the execution before submitting the checkpoint.")
            if turn.get("status") != "completed" or not final_text or len(final_text) > 1024 * 1024:
                raise PreflightError("Codex did not return a complete Auto Test result.")
            return final_text


def _read_completed_item(
    item: dict[str, object],
    mcp_tools: dict[str, frozenset[str]],
    successful: set[str],
    *,
    reference_hashes: set[bytes],
    computer_use: ComputerHost | None,
) -> str | None:
    if item.get("type") == "mcpToolCall":
        _record_mcp_call(
            item,
            mcp_tools,
            successful,
            computer_use=computer_use,
            reference_hashes=reference_hashes,
        )
    text = item.get("text")
    return text if item.get("type") == "agentMessage" and isinstance(text, str) else None


def _record_mcp_call(
    item: dict[str, object],
    mcp_tools: dict[str, frozenset[str]],
    successful: set[str],
    *,
    reference_hashes: set[bytes],
    computer_use: ComputerHost | None,
) -> None:
    server, tool = item.get("server"), item.get("tool")
    if computer_use and server == COMPUTER_USE_SERVER:
        if tool == "list_apps" and isinstance(computer_use, IosHost):
            return
        allowed = (
            (computer_use.target,)
            if isinstance(computer_use, ChromiumHost)
            else (computer_use.value, *computer_use.names)
        )
        if _fields(item.get("arguments")).get("app") not in allowed:
            raise PreflightError(f"Codex requested Computer Use outside {computer_use.names[0]}.")
    elif (
        not isinstance(server, str)
        or not isinstance(tool, str)
        or tool not in mcp_tools.get(server, ())
    ):
        raise PreflightError("Codex reported an MCP call outside the approved read-only tools.")
    result = _fields(item.get("result"))
    if (
        isinstance(server, str)
        and item.get("status") == "completed"
        and result
        and result.get("isError") is not True
    ):
        successful.add(server)
        if not computer_use and len(reference_hashes) < 4096:
            # Only keep bounded, per-task fingerprints, never raw QA tool responses.
            content = result.get("structuredContent") or result.get("content")
            for token in re.finditer(r"[A-Za-z0-9_.-]+", json.dumps(content)[:65536]):
                if len(reference_hashes) >= 4096:
                    break
                reference_hashes.add(hashlib.sha256(token[0].encode()).digest())


async def _handle_call(
    rpc: CodexRpc,
    request_id: object,
    params: dict[str, object],
    thread_id: str,
    turn_id: str,
    tool: AutoTestTool,
    calls: set[str],
    execution: ExecutionTurn | None,
) -> str | None:
    call_id = params.get("callId")
    if (
        not isinstance(request_id, (str, int))
        or not isinstance(call_id, str)
        or not call_id
        or call_id in calls
        or params.get("threadId") != thread_id
        or params.get("turnId") != turn_id
        or params.get("tool") != tool.name
        or params.get("namespace") is not None
    ):
        raise PreflightError("Codex sent an unexpected Auto Test tool request.")
    if tool.max_calls is not None and len(calls) >= tool.max_calls:
        raise PreflightError("Codex exceeded the Auto Test tool call limit.")
    calls.add(call_id)
    if execution:
        reply = await execution.dispatch(request_id, _fields(params.get("arguments")), tool)
        if isinstance(reply, str):
            return reply
    else:
        reply = await tool.handle(params.get("arguments"))
    await rpc.send({"id": request_id, "result": {"success": True, "contentItems": [reply]}})
    return None


def _fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _strict_output_schema(schema: dict[str, object]) -> dict[str, object]:
    """Require every generated field while keeping defaults for stored records."""

    strict = dict(schema)
    strict.pop("default", None)
    strict.pop("title", None)
    for key in ("properties", "$defs"):
        if key in schema:
            children = _fields(schema[key])
            strict[key] = {
                name: _strict_output_schema(_fields(child)) for name, child in children.items()
            }
            if key == "properties":
                strict["required"] = list(children)
    for key in ("anyOf", "oneOf", "allOf", "prefixItems"):
        variants = schema.get(key)
        if isinstance(variants, list):
            strict[key] = [
                _strict_output_schema(_fields(item)) for item in cast(list[object], variants)
            ]
    if isinstance(schema.get("items"), dict):
        strict["items"] = _strict_output_schema(_fields(schema["items"]))
    return strict


def _id(value: object) -> str:
    identifier = _fields(value).get("id")
    if not isinstance(identifier, str) or not identifier:
        raise CodexRpcError()
    return identifier
