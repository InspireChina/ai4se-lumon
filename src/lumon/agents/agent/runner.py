"""The provider-neutral seam for local Agent CLI execution."""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Protocol

from lumon.agents.agent.config import (
    DEFAULT_AGENT_MODEL,
    DEFAULT_AGENT_REASONING_EFFORT,
    AgentConfig,
)
from lumon.agents.agent.model import (
    AgentErrorCode,
    AgentEvent,
    AgentProgress,
    AgentResult,
    ProgressPhase,
)
from lumon.errors import AgentConfigError
from lumon.flows.protocol import extract_flow_selection
from lumon.tools.codex import (
    CodexErrorCode,
    CodexEvent,
    CodexRequest,
    CodexTool,
)
from lumon.tools.codex_app_server import execute_steerable
from lumon.tools.steering import SteeringControl

ProgressCallback = Callable[[AgentProgress], Awaitable[None]]
AgentEventCallback = Callable[[AgentEvent], Awaitable[None]]


class CodexAgentRunner:
    """Adapt the shared Codex tool to Agent's conversational Agent contract."""

    provider = "codex"
    display_name = "Codex"

    def __init__(
        self,
        tool: CodexTool | None = None,
        model: str = DEFAULT_AGENT_MODEL,
        reasoning_effort: str = DEFAULT_AGENT_REASONING_EFFORT,
    ) -> None:
        self.tool = tool or CodexTool(model=model, reasoning_effort=reasoning_effort)

    @property
    def executable(self) -> str:
        """Return the Codex executable used by Agent."""

        return self.tool.executable

    def is_available(self) -> bool:
        """Return whether Agent can launch the shared Codex tool."""

        return self.tool.is_available()

    def is_authenticated(self) -> bool:
        """Return whether the local Codex session is ready for Agent."""

        return self.tool.is_authenticated()

    async def run(
        self,
        workspace: Path,
        prompt: str,
        *,
        agent_session_id: str | None = None,
        images: tuple[Path, ...] = (),
        on_progress: ProgressCallback | None = None,
        on_event: AgentEventCallback | None = None,
        control: SteeringControl | None = None,
    ) -> AgentResult:
        """Run Codex and apply Agent's requirement for a replyable final text."""

        progress: list[AgentProgress] = []
        selected_flow_id: str | None = None
        last_reply_text: str | None = None

        async def observe(event: CodexEvent) -> None:
            nonlocal last_reply_text, selected_flow_id
            if event.kind == "turn_started":
                last_reply_text = None
                selected_flow_id = None
            if event.kind == "message" and event.text:
                marker_flow_id, _marker_status, cleaned_text = extract_flow_selection(event.text)
                if marker_flow_id is not None:
                    selected_flow_id = marker_flow_id
                if cleaned_text.strip():
                    last_reply_text = cleaned_text
            activity = _agent_event_from_codex_event(event)
            if activity is not None and on_event is not None:
                await on_event(activity)
            candidate = _progress_from_event(event)
            if candidate is None:
                return
            progress.append(candidate)
            if on_progress is not None:
                await on_progress(candidate)

        request = CodexRequest(
            workspace=workspace,
            prompt=prompt,
            resume_session_id=agent_session_id,
            images=images,
        )
        if control is None:
            result = await self.tool.execute(request, on_event=observe)
        else:
            result = await execute_steerable(self.tool, request, control, on_event=observe)
        if result.status == "timed_out":
            return AgentResult(
                status="timed_out",
                progress=tuple(progress),
                error_code=AgentErrorCode.TIMEOUT,
                agent_session_id=result.agent_session_id,
                flow_id=selected_flow_id,
            )
        if result.status == "failed":
            return AgentResult(
                status="failed",
                progress=tuple(progress),
                error_code=_map_error_code(result.error_code),
                return_code=result.return_code,
                failure_diagnostic=result.failure_diagnostic,
                agent_session_id=result.agent_session_id,
                flow_id=selected_flow_id,
            )
        # A replaced app-server turn must never reuse the interrupted turn's text.
        source_text = (
            result.final_text if control is not None else result.final_text or last_reply_text
        )
        if not source_text:
            return AgentResult(
                status="failed",
                progress=tuple(progress),
                error_code=AgentErrorCode.EMPTY_RESULT,
                return_code=result.return_code,
                agent_session_id=result.agent_session_id,
                flow_id=selected_flow_id,
            )
        flow_id, _flow_status, final_text = extract_flow_selection(source_text)
        flow_id = flow_id or selected_flow_id
        if control is None and not final_text.strip() and last_reply_text is not None:
            final_text = last_reply_text
        return AgentResult(
            status="succeeded",
            final_text=final_text,
            progress=tuple(progress),
            return_code=result.return_code,
            agent_session_id=result.agent_session_id,
            flow_id=flow_id,
        )


class AgentRunner(Protocol):
    """Small interface used by Agent to run one request through an Agent CLI.

    Implementations own provider-specific command construction, event parsing,
    authentication checks, and error translation. Agent only depends on this
    interface and the provider-neutral :class:`AgentResult` contract.
    """

    @property
    def provider(self) -> str:
        """Return the stable provider identifier used for diagnostics and runs."""

        ...

    @property
    def display_name(self) -> str:
        """Return the human-readable provider name used in user messages."""

        ...

    @property
    def executable(self) -> str:
        """Return the resolved executable path or command name."""

        ...

    def is_available(self) -> bool:
        """Return whether the provider executable can be launched locally."""

        ...

    def is_authenticated(self) -> bool:
        """Return whether the local provider session is ready to use."""

        ...

    async def run(
        self,
        workspace: Path,
        prompt: str,
        *,
        agent_session_id: str | None = None,
        images: tuple[Path, ...] = (),
        on_progress: ProgressCallback | None = None,
        on_event: AgentEventCallback | None = None,
        control: SteeringControl | None = None,
    ) -> AgentResult:
        """Run one bounded request and return safe progress and final output."""

        ...


def agent_codex_environment(codex_home: Path) -> dict[str, str]:
    """Separate both the session files and their index from desktop Codex."""

    if codex_home.is_symlink():
        raise AgentConfigError(f"The Agent Codex profile must be a local directory: {codex_home}")
    return {
        **os.environ,
        "LUMON_HOME": str(codex_home.parent),
        "CODEX_HOME": str(codex_home),
        "CODEX_SQLITE_HOME": str(codex_home),
    }


def create_agent_runner(
    config: AgentConfig | None = None,
    *,
    codex_home: Path | None = None,
    ephemeral: bool = False,
    exclude_environment_prefixes: tuple[str, ...] = (),
) -> AgentRunner:
    """Create the configured runner without leaking provider details to Agent.

    Codex is the only supported provider today. Keeping selection here makes
    adding another concrete runner a localized change instead of a service-wide
    conditional.
    """

    provider = config.agent_provider if config is not None else "codex"
    if provider == "codex":
        model = config.agent_model if config is not None else DEFAULT_AGENT_MODEL
        reasoning_effort = (
            config.agent_reasoning_effort if config is not None else DEFAULT_AGENT_REASONING_EFFORT
        )
        environment = agent_codex_environment(codex_home) if codex_home is not None else None
        if exclude_environment_prefixes:
            inherited = environment if environment is not None else os.environ
            environment = {
                key: item
                for key, item in inherited.items()
                if not key.startswith(exclude_environment_prefixes)
            }
        return CodexAgentRunner(
            tool=CodexTool(
                environment=environment,
                model=model,
                reasoning_effort=reasoning_effort,
                ephemeral=ephemeral,
            )
        )
    raise AgentConfigError(f"Unsupported Agent provider: {provider}")


def _progress_from_event(event: CodexEvent) -> AgentProgress | None:
    """Convert an explicit Codex progress event into Agent's typed contract."""

    if event.kind != "progress" or event.phase is None or not event.text:
        return None
    try:
        phase = ProgressPhase(event.phase)
    except ValueError:
        return None
    message = event.text.strip()
    if not message or len(message) > 60:
        return None
    return AgentProgress(
        phase=phase,
        message=message,
        notify_requested=event.notify_requested,
    )


def _agent_event_from_codex_event(event: CodexEvent) -> AgentEvent | None:
    if event.kind == "session":
        return AgentEvent(kind="session", agent_session_id=event.agent_session_id)
    if event.kind == "progress":
        kind = "progress"
    elif event.kind == "command_execution":
        kind = "command_execution"
    elif event.kind == "file_change":
        kind = "file_change"
    else:
        return None
    lifecycle = event.lifecycle or "observed"
    return AgentEvent(
        kind=kind,
        lifecycle=lifecycle,
        operation_id=event.operation_id,
        phase=event.phase,
        text=event.text,
        command=event.command,
        output=event.output,
        status=event.status,
        exit_code=event.exit_code,
    )


def _map_error_code(error_code: CodexErrorCode | None) -> AgentErrorCode:
    if error_code == CodexErrorCode.SESSION_UNAVAILABLE:
        return AgentErrorCode.SESSION_UNAVAILABLE
    if error_code == CodexErrorCode.TIMEOUT:
        return AgentErrorCode.TIMEOUT
    if error_code == CodexErrorCode.CLI_NOT_FOUND:
        return AgentErrorCode.CLI_NOT_FOUND
    if error_code == CodexErrorCode.START_FAILED:
        return AgentErrorCode.START_FAILED
    return AgentErrorCode.EXECUTION_FAILED
