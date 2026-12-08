"""Run bounded Auto Test turns through the signed-in Codex CLI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import tomllib
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from urllib.parse import unquote

from pydantic import ValidationError

from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.runner import agent_codex_environment
from lumon.auto_test.config import IDENTIFIER_PATTERN, production_marker
from lumon.auto_test.ios_computer import IOS_TOOLS, IosComputerUse
from lumon.auto_test.process import build_environment
from lumon.errors import LumonError, PreflightError
from lumon.tools.codex import CodexTool
from lumon.tools.codex_mcp import CodexMcpManager
from lumon.tools.codex_rpc import CodexRpc, CodexRpcError
from lumon.version import __version__

COMPUTER_USE_SERVER = "computer-use"
SCOPED_IOS_SERVER = "lumon_ios_computer_use"
SIMULATOR_APP_ID = "com.apple.iphonesimulator"
_COMPUTER_USE_CLIENT = Path(
    "Codex Computer Use.app/Contents/SharedSupport/SkyComputerUseClient.app/"
    "Contents/MacOS/SkyComputerUseClient"
)
_COMPUTER_USE_UNAVAILABLE = "Set up Codex Computer Use on the Auto Test worker."


class ComputerUseUnavailable(PreflightError):
    """Native Computer Use was unavailable before the model turn started."""


# Jira and screenshots enter the model as data. Keep shell and unrelated tools off.
_CONFIG = (
    "features.shell_tool=false",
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
    describe: Callable[[], Awaitable[str]] | None = None


class CodexTestRunner:
    def __init__(self, cli: CodexTool) -> None:
        self.cli = cli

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
        timeout: float,
        screenshot: bytes | None = None,
    ) -> str:
        async with self.session() as session:
            return await session.turn(
                prompt,
                tool,
                output_schema,
                instructions=instructions,
                timeout=timeout,
                screenshot=screenshot,
            )

    async def available_mcp_servers(self, workspace: Path) -> tuple[str, ...]:
        configs = await self._workspace_mcp_configs(workspace)
        return tuple(
            sorted(name for name, config in configs.items() if _qa_mcp_config(name, config))
        )

    async def require_computer_use(self, workspace: Path) -> None:
        if not self.cli.is_available():
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)
        async with self.session(computer_use=True, workspace=workspace) as session:
            await session.check_computer_use()

    async def _workspace_mcp_configs(self, workspace: Path) -> dict[str, dict[str, object]]:
        environment = build_environment()
        if codex_home := os.environ.get("CODEX_HOME"):
            environment["CODEX_HOME"] = codex_home
        manager = CodexMcpManager(self.cli.binary, environment=environment)
        return await manager.configured_servers(workspace)

    @asynccontextmanager
    async def session(
        self,
        *,
        allowed_mcp_servers: tuple[str, ...] = (),
        workspace: Path | None = None,
        computer_use: bool = False,
        scoped_ios: IosComputerUse | None = None,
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
                scoped_ios=scoped_ios,
            )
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
        computer_use: bool = False,
        scoped_ios: IosComputerUse | None = None,
    ) -> None:
        self.cli = cli
        self.scratch = scratch
        self.rpc = CodexRpc(allow_tool_calls=True)
        self.thread_id: str | None = None
        self.tool_name: str | None = None
        self.turn_number = 0
        self.turn_completed = False
        self.allowed_mcp_servers = allowed_mcp_servers
        self.workspace_mcp_configs = workspace_mcp_configs
        self.workspace = workspace
        self.computer_use = computer_use
        self.scoped_ios = scoped_ios
        self._mcp_tools: dict[str, frozenset[str]] = {}
        self.successful_mcp_servers: set[str] = set()

    async def close(self) -> None:
        await self.rpc.close(
            kill_tools=self.computer_use
            or self.scoped_ios is not None
            or bool(self.allowed_mcp_servers)
            or not self.turn_completed
        )

    async def check_computer_use(self) -> None:
        try:
            thread = await self._thread(None, "")
            tools = await self._server_tools(thread, COMPUTER_USE_SERVER)
        except (CodexRpcError, OSError, TimeoutError) as exc:
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE) from exc
        if not {"get_app_state", "click", "type_text", "scroll"} <= tools.keys():
            raise ComputerUseUnavailable(_COMPUTER_USE_UNAVAILABLE)

    async def turn(
        self,
        prompt: str,
        tool: AutoTestTool | None,
        output_schema: dict[str, object],
        *,
        instructions: str,
        timeout: float,
        screenshot: bytes | None = None,
    ) -> str:
        inputs: list[dict[str, str]] = [{"type": "text", "text": prompt}]
        self.turn_completed = False
        self.successful_mcp_servers.clear()
        try:
            async with asyncio.timeout(timeout):
                thread_id = await self._thread(tool, instructions)
                self.turn_number += 1
                if screenshot is not None:
                    image = self.scratch / f"screen-{self.turn_number}.png"
                    image.write_bytes(screenshot)
                    inputs.append({"type": "localImage", "path": str(image)})
                started = await self.rpc.request(
                    "turn/start",
                    {
                        "threadId": thread_id,
                        "input": inputs,
                        "effort": self.cli.reasoning_effort,
                        "outputSchema": _strict_output_schema(output_schema),
                    },
                )
                turn_id = _id(started.get("turn"))
                result = await _finish_turn(
                    self.rpc,
                    thread_id,
                    turn_id,
                    tool,
                    self._mcp_tools,
                    self.successful_mcp_servers,
                    computer_use=self.computer_use,
                )
                self.turn_completed = True
                return result
        except TimeoutError as exc:
            raise PreflightError("Codex timed out during Auto Test.") from exc
        except ValidationError as exc:
            raise PreflightError("Codex returned invalid Auto Test tool input.") from exc
        except (CodexRpcError, OSError) as exc:
            raise PreflightError(
                "Codex CLI could not complete Auto Test. Check the Agent login and CLI version."
            ) from exc

    async def _thread(self, tool: AutoTestTool | None, instructions: str) -> str:
        tool_name = tool.name if tool is not None else None
        if self.thread_id is None:
            environment = {
                name: value
                for name, value in (self.cli.environment or build_environment()).items()
                if not name.startswith("LUMON_QA_")
            }
            config = _CONFIG if self.computer_use else (*_CONFIG, "features.computer_use=false")
            await self.rpc.start(self.cli.binary, self.scratch, environment, config=config)
            self.thread_id = await self._start_thread(tool, instructions)
            self.tool_name = tool_name
        if tool_name != self.tool_name:
            raise PreflightError("The Auto Test tool cannot change during a Codex session.")
        return self.thread_id

    async def _start_thread(self, tool: AutoTestTool | None, instructions: str) -> str:
        await self.rpc.request(
            "initialize",
            {
                "clientInfo": {"name": "lumon", "title": "Lumon", "version": __version__},
                "capabilities": {"experimentalApi": True},
            },
        )
        await self.rpc.send({"method": "initialized", "params": {}})
        settings = await self.rpc.request("config/read", {"cwd": str(self.scratch)})
        config = _fields(settings.get("config"))
        if not config:
            raise CodexRpcError()
        if self.computer_use and _fields(config.get("features")).get("computer_use") is False:
            raise PreflightError("Codex Computer Use is disabled on the Auto Test worker.")
        servers = await self._thread_servers(_fields(config.get("mcp_servers")))
        app_access = _fields(config.get("computer_use")) if self.computer_use else None
        return await self._open_thread(servers, instructions, tool, app_access=app_access)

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
        elif self.scoped_ios is not None:
            approved[SCOPED_IOS_SERVER] = self.scoped_ios.server_config()
            self._mcp_tools[SCOPED_IOS_SERVER] = frozenset(IOS_TOOLS)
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
            raise PreflightError("No approved QA MCP server is available on this worker.")
        # Discover tools without starting a model turn on the discovery thread.
        probe = await self._open_thread({**disabled, **candidates}, "", None)
        for name in candidates:
            if tools := await self._read_only_tools(probe, name):
                self._mcp_tools[name] = tools
        if not self._mcp_tools:
            raise PreflightError("No approved MCP tool reports read-only access.")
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
        *,
        app_access: dict[str, object] | None = None,
    ) -> str:
        config: dict[str, object] = {"mcp_servers": servers}
        if app_access is not None:
            config["computer_use"] = _simulator_app_access(app_access)
        params: dict[str, object] = {
            "cwd": str(self.scratch),
            "model": self.cli.model,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "developerInstructions": instructions,
            "config": config,
            "environments": [],
            "ephemeral": True,
        }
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
        return _id(started.get("thread"))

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


def _qa_mcp_config(name: str, config: dict[str, object]) -> bool:
    if (
        name.casefold() == COMPUTER_USE_SERVER
        or not re.fullmatch(IDENTIFIER_PATTERN, name)
        or config.get("enabled") is False
        or production_marker(name)
    ):
        return False
    if not config.get("command") and not config.get("url"):
        return False
    encoded = json.dumps(config)
    # The worker's Codex and its servers must never receive browser login variables.
    if "LUMON_QA_" in encoded.upper():
        return False
    destination = " ".join(str(config.get(key, "")) for key in ("url", "args", "env"))
    return not production_marker(unquote(destination))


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


def _simulator_app_access(inherited: dict[str, object]) -> dict[str, object]:
    apps = _fields(_fields(inherited.get("macos")).get("bundle_ids"))
    simulator = apps.get(SIMULATOR_APP_ID, inherited.get("default_app_access", "allow"))
    return {
        "default_app_access": "deny",
        "macos": {
            "bundle_ids": {
                **dict.fromkeys(apps, "deny"),
                SIMULATOR_APP_ID: "allow" if simulator == "allow" else "deny",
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
    computer_use: bool,
) -> str:
    calls: set[str] = set()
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
            await _handle_call(rpc, message.get("id"), params, thread_id, turn_id, tool, calls)
            continue
        if params.get("threadId") != thread_id:
            continue
        if method == "item/completed" and params.get("turnId") == turn_id:
            text = _read_completed_item(
                _fields(params.get("item")),
                mcp_tools,
                successful_mcp_servers,
                computer_use=computer_use,
            )
            if text is not None:
                final_text = text
        if method == "turn/completed":
            turn = _fields(params.get("turn"))
            if turn.get("id") != turn_id:
                continue
            if turn.get("status") != "completed" or not final_text or len(final_text) > 1024 * 1024:
                raise PreflightError("Codex did not return a complete Auto Test result.")
            return final_text


def _read_completed_item(
    item: dict[str, object],
    mcp_tools: dict[str, frozenset[str]],
    successful: set[str],
    *,
    computer_use: bool,
) -> str | None:
    if item.get("type") == "mcpToolCall":
        _record_mcp_call(item, mcp_tools, successful, computer_use=computer_use)
    text = item.get("text")
    return text if item.get("type") == "agentMessage" and isinstance(text, str) else None


def _record_mcp_call(
    item: dict[str, object],
    mcp_tools: dict[str, frozenset[str]],
    successful: set[str],
    *,
    computer_use: bool,
) -> None:
    server, tool = item.get("server"), item.get("tool")
    if computer_use and server == COMPUTER_USE_SERVER:
        if tool == "list_apps":
            return
        if _fields(item.get("arguments")).get("app") not in (SIMULATOR_APP_ID, "Simulator"):
            raise PreflightError("Codex requested Computer Use outside Simulator.")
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


async def _handle_call(
    rpc: CodexRpc,
    request_id: object,
    params: dict[str, object],
    thread_id: str,
    turn_id: str,
    tool: AutoTestTool,
    calls: set[str],
) -> None:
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
    reply = await tool.handle(params.get("arguments"))
    items = [reply]
    if tool.describe is not None and (summary := await tool.describe()):
        items.append({"type": "inputText", "text": f"Visible controls\n{summary}"})
    await rpc.send({"id": request_id, "result": {"success": True, "contentItems": items}})


def _fields(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _strict_output_schema(schema: dict[str, object]) -> dict[str, object]:
    """Require every generated field while keeping defaults for stored records."""

    strict = dict(schema)
    strict.pop("default", None)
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
