"""Orchestrate Feishu messages, Workspace context, Agent execution, and persistence."""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import time
import traceback
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

from lumon.agents.agent.access import Admission
from lumon.agents.agent.config import AgentConfig, AgentConfigStore
from lumon.agents.agent.feishu import AgentFeishuChannel
from lumon.agents.agent.model import (
    AgentErrorCode,
    AgentEvent,
    AgentProgress,
    AgentResult,
    AgentRunResult,
    AgentRunStatus,
    InboundImage,
    InboundMessage,
    Message,
    ProgressPhase,
    RecalledMessage,
    WorkspaceContext,
)
from lumon.agents.agent.prompt import feishu_source_rules_text, has_feishu_source_markers
from lumon.agents.agent.reference_context import (
    ChatAttachmentEvidence,
    ReferenceContext,
    read_reference_context,
)
from lumon.agents.agent.runner import (
    AgentEventCallback,
    AgentRunner,
    ProgressCallback,
    create_agent_runner,
)
from lumon.agents.agent.session_store import AgentSessionStore
from lumon.agents.agent.soul import SoulLoader
from lumon.agents.agent.steering_policy import steering_policy
from lumon.agents.agent.workspace_context import WorkspaceContextBuilder
from lumon.errors import AgentConfigError, AgentRuntimeError, LumonError
from lumon.flows.catalog import FlowCatalog
from lumon.flows.model import FlowBrief
from lumon.flows.protocol import extract_flow_selection
from lumon.observability import (
    AgentTelemetry,
    AgentTrace,
    NoopAgentTelemetry,
    ObservationType,
    TelemetryMetadata,
    TelemetryStatus,
    TraceSpan,
    create_agent_telemetry,
)
from lumon.tools.safety import sanitize_output
from lumon.tools.steering import SteeringControl, SteeringInput
from lumon.usage import record_usage
from lumon.workspace.layout import WorkspaceLayout
from lumon.workspace.registry import WorkspaceRegistry

logger = logging.getLogger(__name__)
_CODEX_TRACE_CONTENT_LIMIT = 4096
_AGENT_ERROR_LOG_LIMIT = 16 * 1024
_STARTUP_HISTORY_WINDOW = timedelta(hours=24)
_STARTUP_HISTORY_TIMEOUT_SECONDS = 15
_DEFAULT_PROMPT_REFRESH_INTERVAL = 10


class _AccessRevoked(asyncio.CancelledError):
    """The grant changed while this turn was preparing its context."""


@dataclass(slots=True)
class _ActiveExecution:
    control: SteeringControl
    message: InboundMessage
    session_id: str
    context: WorkspaceContext
    builder: WorkspaceContextBuilder
    image_directory: Path
    followups: list[asyncio.Task[None]] = field(default_factory=lambda: list[asyncio.Task[None]]())


class AgentService:
    """Coordinate the Agent message lifecycle with per-conversation ordering."""

    def __init__(
        self,
        config_store: AgentConfigStore | None = None,
        registry: WorkspaceRegistry | None = None,
        session_store: AgentSessionStore | None = None,
        soul_loader: SoulLoader | None = None,
        agent_runner: AgentRunner | None = None,
        channel: AgentFeishuChannel | None = None,
        now: Callable[[], datetime] | None = None,
        telemetry: AgentTelemetry | None = None,
        prompt_refresh_interval: int = _DEFAULT_PROMPT_REFRESH_INTERVAL,
    ) -> None:
        self.config_store = config_store or AgentConfigStore(
            registry.layout.root if registry else None
        )
        self.registry = registry or WorkspaceRegistry(self.config_store.layout.root)
        self.session_store = session_store or AgentSessionStore(self.config_store.layout.root)
        self.soul_loader = soul_loader or SoulLoader()
        self.agent_runner = agent_runner
        self._owns_agent_runner = agent_runner is None
        self._codex_home = self.config_store.codex_home if self._owns_agent_runner else None
        self._channel = channel
        self._now = now or (lambda: datetime.now(UTC))
        self._telemetry = telemetry
        self._owns_telemetry = telemetry is None
        self._turn_telemetry: dict[str, AgentTelemetry] = {}
        self._telemetry_shutdown = False
        self._config: AgentConfig | None = None
        self._context_builder: WorkspaceContextBuilder | None = None
        self._conversation_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._tasks_by_event: dict[str, asyncio.Task[None]] = {}
        self._stop_event: asyncio.Event | None = None
        self._active_executions: dict[str, _ActiveExecution] = {}
        self._steered_parents: dict[str, InboundMessage] = {}
        self._waiting_messages: dict[str, InboundMessage] = {}
        self._thread_repositories: dict[str, tuple[str, ...]] = {}
        self._prompt_refresh_interval = max(0, prompt_refresh_interval)
        self._stopping = False

    async def run_forever(self) -> None:
        """Start the Feishu WebSocket lifecycle and recover pending messages."""

        recovery_task: asyncio.Task[None] | None = None
        try:
            self._ensure_runtime()
            assert self._channel is not None
            if self._context_builder is None:
                raise AgentRuntimeError("Agent Workspace context is not ready.")
            self._context_builder.resolve_workspace()
            stop_event = self._stop_event = asyncio.Event()
            known_chats = self.session_store.known_direct_chats(self._access_app_id())
            recovery_complete = asyncio.Event()
            recalled_during_startup: set[str] = set()

            async def on_message(message: InboundMessage) -> None:
                if not message.is_group and message.chat_id in known_chats:
                    await recovery_complete.wait()
                if message.message_id not in recalled_during_startup:
                    await self.handle_message(message)

            async def on_recalled(message: RecalledMessage) -> None:
                if not recovery_complete.is_set():
                    recalled_during_startup.add(message.message_id)
                await self.handle_recalled(message)

            await self._channel.connect(on_message, on_recalled)
            if self._stopping:
                return
            for message in self.session_store.recover_pending():
                if not self._can_execute(message):
                    continue
                session = self.session_store.get_or_create_session(message)
                self._schedule(message, session.session_id)
            recovery_task = asyncio.create_task(
                self._recover_direct_history(
                    known_chats, recovery_complete, recalled_during_startup
                )
            )
            await stop_event.wait()
        finally:
            if recovery_task is not None:
                recovery_task.cancel()
                await asyncio.gather(recovery_task, return_exceptions=True)
            await self._shutdown_tasks()
            try:
                if self._channel is not None:
                    await self._channel.disconnect()
            finally:
                self._shutdown_telemetry()

    async def _recover_direct_history(
        self,
        known_chats: dict[str, datetime],
        recovery_complete: asyncio.Event,
        recalled: set[str],
    ) -> None:
        channel = self._channel
        assert channel is not None
        end_time = self._now()
        # shortcut: recover recent known DMs, add a durable cursor if longer outages are needed.
        earliest = end_time - _STARTUP_HISTORY_WINDOW
        end_ms = int(end_time.timestamp() * 1000)
        try:
            async with asyncio.timeout(_STARTUP_HISTORY_TIMEOUT_SECONDS):
                for chat_id, known_since in known_chats.items():
                    start_ms = int(max(earliest, known_since).timestamp() * 1000)
                    try:
                        async for message_id in channel.direct_history_ids(
                            chat_id, start_ms=start_ms, end_ms=end_ms
                        ):
                            if message_id in recalled or self.session_store.event_status(
                                message_id
                            ):
                                continue
                            message = await channel.fetch_direct_history_message(
                                chat_id, message_id
                            )
                            if message is not None and message_id not in recalled:
                                await self.handle_message(message)
                    except AgentRuntimeError:
                        logger.warning("Feishu direct chat history unavailable. Check bot access.")
        except TimeoutError:
            logger.warning("Feishu startup chat recovery timed out.")
        finally:
            recovery_complete.set()

    async def stop(self) -> None:
        """Request a graceful stop for the channel and in-flight message tasks."""

        if self._stop_event is not None:
            self._stop_event.set()
        await self._shutdown_tasks()
        try:
            if self._channel is not None:
                await self._channel.disconnect()
        finally:
            self._shutdown_telemetry()

    def _access_app_id(self) -> str:
        # A daemon with old credentials must not accept commands for a new bot.
        if self._config is None:
            return ""
        try:
            saved = self.config_store.load()
        except AgentConfigError:
            # Only existing members of the connected app can receive configuration diagnostics.
            return self._config.feishu_app_id
        if not saved.enabled or saved.feishu_app_id != self._config.feishu_app_id:
            return ""
        return saved.feishu_app_id

    def _check_access(self, message: InboundMessage) -> Admission:
        return self.session_store.access.evaluate(self._access_app_id(), message)

    def _can_execute(self, message: InboundMessage) -> bool:
        if self.session_store.access.permits(self._access_app_id(), message):
            return True
        self.session_store.mark_event_cancelled(message.event_id)
        return False

    async def handle_message(self, message: InboundMessage) -> None:
        """Admit one normalized message and enqueue it without duplicate work."""

        if not message.admitted or not (message.text.strip() or message.images or message.files):
            return
        self._ensure_runtime()
        if message.access_key is None:
            assert self._channel is not None
            approved = await self._channel.admit_live(message)
            if approved is None or not approved.access_key:
                return
            message = approved
        elif not self.session_store.access.permits(self._access_app_id(), message):
            return
        policy = steering_policy(message.user_text)
        accepted = self.session_store.accept_message(message, use_shared_context=policy is None)
        if accepted is None or message.should_defer:
            return
        message, session_id = accepted
        if policy is not None:
            # Persist the hold before any async work, so a crash cannot resume stale writes.
            self.session_store.request_write_control(
                session_id, message.event_id, pause=policy == "pause"
            )
            active = self._active_executions.get(message.conversation_key)
            if active is not None:
                active.control.policy = policy
        self._schedule(message, session_id)

    async def handle_recalled(self, message: RecalledMessage) -> None:
        """Cancel the active Agent request associated with a recalled message."""

        event_id = self.session_store.request_message_cancellation(message.message_id)
        if event_id is None:
            return
        self._waiting_messages.pop(event_id, None)
        parent = self._steered_parents.get(event_id)
        if parent is not None:
            self.session_store.mark_event_cancelled(event_id)
            parent_event = self.session_store.request_message_cancellation(parent.message_id)
            if parent_event is not None:
                event_id = parent_event
        task = self._tasks_by_event.get(event_id)
        if task is None or task.done():
            self.session_store.mark_event_cancelled(event_id)
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def wait_for_idle(self) -> None:
        """Wait for currently scheduled messages; useful for integration tests."""

        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)

    def _ensure_runtime(self) -> None:
        if self._config is not None:
            return
        config = self.config_store.load().for_scenario("agent")
        if not config.enabled:
            raise AgentConfigError("Agent is disabled. Enable it with `lumon agent configure`.")
        self._config = config
        self._context_builder = WorkspaceContextBuilder(
            config=config,
            registry=self.registry,
            soul_loader=self.soul_loader,
        )
        if self._telemetry is None:
            self._telemetry = self._new_telemetry(config)
        if self.agent_runner is None:
            self.agent_runner = create_agent_runner(config, codex_home=self._codex_home)
        if self._channel is None:
            self._channel = AgentFeishuChannel(config)
        self._channel.check_access = self._check_access

    @staticmethod
    def _new_telemetry(config: AgentConfig) -> AgentTelemetry:
        try:
            return create_agent_telemetry(config)
        except Exception as exc:
            logger.warning("Agent telemetry setup failed (%s).", type(exc).__name__)
            return NoopAgentTelemetry()

    def _release_telemetry(self, telemetry: AgentTelemetry) -> None:
        if any(active is telemetry for active in self._turn_telemetry.values()):
            return
        try:
            telemetry.shutdown()
        except Exception as exc:
            logger.warning("Agent telemetry shutdown failed (%s).", type(exc).__name__)

    def _load_execution_runtime(self, config: AgentConfig) -> tuple[AgentConfig, AgentRunner]:
        saved_config = self.config_store.load().for_scenario("agent")
        execution_config = replace(
            config,
            default_workspace_id=saved_config.default_workspace_id,
            enabled=saved_config.enabled,
            observability=saved_config.observability,
            agent_model=saved_config.agent_model,
            agent_reasoning_effort=saved_config.agent_reasoning_effort,
        )
        runner = self.agent_runner
        if runner is None or (self._owns_agent_runner and execution_config != config):
            runner = create_agent_runner(execution_config, codex_home=self._codex_home)
        # Publish all references together, before the first await in this turn.
        if execution_config != config:
            builder = WorkspaceContextBuilder(execution_config, self.registry, self.soul_loader)
            if self._owns_telemetry and config.observability != execution_config.observability:
                previous = self._telemetry
                self._telemetry = self._new_telemetry(execution_config)
                if previous is not None and previous is not self._telemetry:
                    self._release_telemetry(previous)
            self._context_builder = builder
        self._config = execution_config
        self.agent_runner = runner
        return execution_config, runner

    def _schedule(self, message: InboundMessage, session_id: str, *, steer: bool = True) -> None:
        if self._stopping:
            return  # Claimed but undelivered events stay durable for restart recovery.
        active = self._active_executions.get(message.conversation_key) if steer else None
        if active is not None and not active.control.closed:
            task = asyncio.create_task(self._steer_message(message, active))
            active.followups.append(task)
            self._steered_parents[message.event_id] = active.message
        else:
            self._waiting_messages[message.event_id] = message
            task = asyncio.create_task(self._process(message, session_id))
        self._tasks.add(task)
        self._tasks_by_event[message.event_id] = task
        task.add_done_callback(self._task_finished)

    async def _process(self, message: InboundMessage, session_id: str) -> None:
        """Run one task and finalize queued cancellation that races its lock."""

        try:
            await self._process_locked(message, session_id)
        except asyncio.CancelledError:
            if self.session_store.is_cancellation_requested(message.event_id):
                self.session_store.mark_event_cancelled(message.event_id)
            raise
        finally:
            telemetry = self._turn_telemetry.pop(message.event_id, None)
            if telemetry is not None and telemetry is not self._telemetry:
                self._release_telemetry(telemetry)

    async def _process_locked(self, message: InboundMessage, session_id: str) -> None:
        lock = self._conversation_locks.setdefault(message.conversation_key, asyncio.Lock())
        async with lock:
            self._waiting_messages.pop(message.event_id, None)
            if self.session_store.event_status(message.event_id) == "merged":
                return
            if self.session_store.is_cancellation_requested(message.event_id):
                self.session_store.mark_event_cancelled(message.event_id)
                return
            if not self._can_execute(message):
                return
            self.session_store.mark_event_status(message.event_id, "processing")
            self.session_store.bind_event_session(message.event_id, session_id)
            session = self.session_store.get_session(session_id)
            if session is None:
                raise AgentRuntimeError("Agent conversation session is not available.")
            config = self._config
            if config is None:
                raise AgentRuntimeError("Agent configuration is not loaded.")
            started_at = _timestamp(self._now())
            run_id = str(uuid4())
            workspace_id: UUID | None = None
            final_text: str | None = None
            status: AgentRunStatus = "failed"
            error_code: str | None = None
            agent_provider: str | None = None
            prompt: str | None = None
            failure_diagnostic: str | None = None
            trace_url: str | None = None
            run_started = False
            completed = False
            typing_reaction_id: str | None = None
            trace_status: TelemetryStatus = "failed"
            trace_error_code: str | None = None
            reply_failed = False
            flow_id: str | None = None
            workspace_path: Path | None = None
            result_return_code: int | None = None
            stage = "load_execution_settings"
            load_error: LumonError | None = None
            runner = self.agent_runner
            try:
                config, runner = self._load_execution_runtime(config)
            except LumonError as exc:
                load_error = exc
            context_builder = self._context_builder
            if self._telemetry is not None:
                self._turn_telemetry[message.event_id] = self._telemetry
            trace = self._start_trace(
                run_id=run_id,
                session_id=session_id,
                event_id=message.event_id,
                sender_id=message.sender_id,
                chat_type=message.chat_type,
                workspace_id=workspace_id,
                provider=runner.provider if runner is not None else config.agent_provider,
                model=config.agent_model,
                reasoning_effort=config.agent_reasoning_effort,
                input_text=message.text,
            )
            try:
                if load_error is not None:
                    raise load_error
                if not config.enabled:
                    raise AgentConfigError("The Lumon Agent is disabled.")
                if runner is None or context_builder is None or self._channel is None:
                    raise AgentRuntimeError("Agent runtime is not ready.")
                trace.update(
                    metadata={
                        "provider": runner.provider,
                        "model": config.agent_model,
                        "reasoning_effort": config.agent_reasoning_effort,
                    }
                )
                stage = "add_typing_reaction"
                typing_reaction_id = await self._add_typing_reaction(message)
                trace_url = await trace.get_url()
                stage = "record_inbound_message"
                self.session_store.record_message(
                    Message(
                        conversation_key=message.conversation_key,
                        direction="inbound",
                        message_id=message.message_id,
                        text=message.text,
                        created_at=started_at,
                        session_id=session_id,
                    )
                )
                stage = "resolve_workspace"
                async with trace.span("workspace.resolve") as workspace_span:
                    context = context_builder.resolve_workspace(interactive=True)
                    workspace_span.update(metadata={"workspace_id": str(context.workspace_id)})
                workspace_id = context.workspace_id
                workspace_path = context.path
                stage = "attach_workspace"
                self.session_store.attach_workspace(message.event_id, workspace_id)
                trace.update(metadata={"workspace_id": str(workspace_id)})
                self._raise_if_cancellation_requested(message.event_id)
                resume_session_id = session.agent_session_id
                if (
                    resume_session_id is not None
                    and session.workspace_id is not None
                    and session.workspace_id != workspace_id
                ):
                    stage = "clear_mismatched_agent_session"
                    self.session_store.clear_agent_session(session_id)
                    resume_session_id = None
                if self._codex_home is not None and session.agent_session_home != str(
                    self._codex_home
                ):
                    # The prior thread belongs to a different Codex process profile.
                    resume_session_id = None
                prior_runs = (
                    self.session_store.count_session_runs(session_id, workspace_id=workspace_id)
                    if resume_session_id is not None and self._prompt_refresh_interval > 0
                    else 0
                )
                refresh_initial_prompt = (
                    resume_session_id is not None
                    and self._prompt_refresh_interval > 0
                    and prior_runs > 0
                    and prior_runs % self._prompt_refresh_interval == 0
                )
                if resume_session_id is None:
                    stage = "load_history"
                    async with trace.span("history.load") as history_span:
                        recent_messages = self.session_store.load_history(
                            session_id,
                            conversation_key=message.conversation_key,
                            legacy_conversation_key=message.legacy_conversation_key,
                        )
                        history = tuple(
                            item
                            for item in recent_messages
                            if item.direction != "inbound" or item.message_id != message.message_id
                        )
                        history_span.update(metadata={"message_count": len(history)})
                    stage = "build_prompt"
                    async with trace.span("prompt.build") as prompt_span:
                        prompt = await asyncio.to_thread(
                            context_builder.build_prompt,
                            context,
                            history,
                            message.text,
                            channel_context=message.channel_context,
                        )
                        prompt_span.update(metadata={"prompt_length": len(prompt)})
                elif refresh_initial_prompt:
                    stage = "build_prompt"
                    async with trace.span("prompt.build") as prompt_span:
                        prompt = await asyncio.to_thread(
                            context_builder.build_prompt,
                            context,
                            (),
                            message.text,
                            channel_context=message.channel_context,
                        )
                        prompt_span.update(
                            metadata={
                                "prompt_length": len(prompt),
                                "periodic_refresh": True,
                            }
                        )
                else:
                    previous_repositories = self._thread_repositories.get(resume_session_id)
                    repos_changed = (
                        previous_repositories is None
                        or previous_repositories != context.repositories
                    )
                    prompt = await asyncio.to_thread(
                        context_builder.build_resume_prompt,
                        message.text,
                        channel_context=message.channel_context,
                        repositories=context.repositories if repos_changed else None,
                        include_repository_guidance=repos_changed,
                        repositories_unchanged=not repos_changed,
                        capability_briefs=context.capability_briefs,
                        flow_briefs=context.flow_briefs,
                    )
                trace.update(
                    input_text=prompt,
                    metadata={"resumed_agent_session": resume_session_id is not None},
                )
                agent_provider = runner.provider
                stage = "record_run_started"
                self.session_store.record_run_started(
                    run_id=run_id,
                    event_id=message.event_id,
                    session_id=session_id,
                    conversation_key=message.conversation_key,
                    workspace_id=workspace_id,
                    agent_provider=agent_provider,
                    prompt_text=prompt,
                    started_at=started_at,
                    trace_url=trace_url,
                )
                run_started = True
                reporter = _ProgressReporter(self._channel, message)
                stage = "read_reference_context"
                with tempfile.TemporaryDirectory(prefix="lumon-feishu-inputs-") as image_directory:
                    image_root = Path(image_directory)
                    references = ReferenceContext()
                    if steering_policy(message.user_text) is None:
                        references = await self._read_message_context(message, image_root)
                    agent_prompt = _append_reference_context(
                        prompt,
                        references,
                        user_message=message.text,
                    )
                    image_paths = references.images
                    stage = "run_agent"
                    async with trace.span(
                        "codex.exec",
                        as_type="tool",
                        metadata={
                            "provider": runner.provider,
                            "model": config.agent_model,
                            "reasoning_effort": config.agent_reasoning_effort,
                            "resumed_agent_session": resume_session_id is not None,
                            "image_count": len(image_paths),
                        },
                    ) as codex_span:
                        event_observer = _CodexTraceObserver(codex_span)
                        result: AgentResult | None = None
                        with record_usage(
                            self.registry.layout.root,
                            workspace_id,
                            "agent",
                            run_id=run_id,
                            model=config.agent_model,
                            effort=config.agent_reasoning_effort,
                        ) as usage:
                            try:
                                result = await self._run_with_steering(
                                    runner,
                                    context_builder,
                                    context,
                                    message,
                                    session_id,
                                    agent_prompt,
                                    resume_session_id,
                                    image_paths,
                                    image_root,
                                    reporter.notify,
                                    event_observer.observe,
                                )
                            finally:
                                await event_observer.close(
                                    status=result.status if result is not None else "aborted"
                                )
                            assert result is not None
                            failure_diagnostic = result.failure_diagnostic
                            result_return_code = result.return_code
                            (
                                marker_flow_id,
                                _marker_status,
                                cleaned_result_text,
                            ) = extract_flow_selection(result.final_text)
                            if result.final_text is not None:
                                result = replace(
                                    result,
                                    final_text=cleaned_result_text,
                                    flow_id=result.flow_id or marker_flow_id,
                                )
                            flow = _validated_flow(result.flow_id, context)
                            flow_id = flow.flow_id if flow else None
                            usage.flow_id = flow_id
                            usage.status = result.status
                        if flow_id is not None:
                            trace.update(metadata={"flow_id": flow_id})
                        result_metadata: dict[str, str | int | bool] = {
                            "status": result.status,
                            "progress_count": len(result.progress),
                            "return_code": (
                                result.return_code if result.return_code is not None else "none"
                            ),
                            "agent_session_available": result.agent_session_id is not None,
                        }
                        if result.error_code is not None:
                            result_metadata["error_code"] = result.error_code.value
                        codex_span.update(
                            metadata=result_metadata,
                            level=(
                                "ERROR" if result.status in {"failed", "timed_out"} else "DEFAULT"
                            ),
                            status_message=(
                                result.error_code.value if result.error_code is not None else None
                            ),
                        )
                self._raise_if_cancellation_requested(message.event_id)
                if result.agent_session_id is not None:
                    stage = "bind_agent_session"
                    self.session_store.bind_agent_session(
                        session_id,
                        result.agent_session_id,
                        codex_home=self._codex_home,
                    )
                    self._thread_repositories[result.agent_session_id] = context.repositories
                elif (
                    resume_session_id is not None
                    and result.error_code == AgentErrorCode.SESSION_UNAVAILABLE
                ):
                    stage = "clear_unavailable_agent_session"
                    self.session_store.clear_agent_session(session_id)
                    self._thread_repositories.pop(resume_session_id, None)
                elif resume_session_id is not None and result.status == "succeeded":
                    self._thread_repositories[resume_session_id] = context.repositories
                status = result.status
                error_code = result.error_code.value if result.error_code is not None else None
                if result.status == "succeeded" and result.final_text:
                    stage = "sanitize_final_text"
                    final_text = _strip_draft_tags(sanitize_output(result.final_text))
                if status == "succeeded" and final_text:
                    stage = "send_final_reply"
                    async with trace.span(
                        "feishu.reply",
                        metadata={"reply_type": "final"},
                    ) as reply_span:
                        delivered = await self._send(message, final_text)
                        reply_metadata = _reply_metadata(delivered)
                        reply_span.update(metadata=reply_metadata)
                        trace.update(metadata=reply_metadata)
                        if not delivered:
                            reply_failed = True
                            trace_error_code = "feishu_reply_failed"
                    stage = "record_outbound_message"
                    self.session_store.record_message(
                        Message(
                            conversation_key=message.conversation_key,
                            direction="outbound",
                            message_id=None,
                            workspace_id=workspace_id,
                            text=final_text,
                            created_at=_timestamp(self._now()),
                            session_id=session_id,
                        )
                    )
                else:
                    if status == "succeeded":
                        status = "failed"
                        error_code = error_code or AgentErrorCode.EMPTY_RESULT.value
                    stage = "send_failure_reply"
                    async with trace.span(
                        "feishu.reply",
                        metadata={"reply_type": "failure"},
                    ) as reply_span:
                        delivered = await self._send(
                            message,
                            _failure_message(
                                error_code,
                                status=status,
                                agent_name=runner.display_name,
                            ),
                        )
                        reply_metadata = _reply_metadata(delivered)
                        reply_span.update(metadata=reply_metadata)
                        trace.update(metadata=reply_metadata)
                        if not delivered:
                            reply_failed = True
                            trace_error_code = "feishu_reply_failed"
                trace_status = "failed" if reply_failed else status
                completed = True
            except asyncio.CancelledError as exc:
                revoked = isinstance(exc, _AccessRevoked)
                if revoked or self.session_store.is_cancellation_requested(message.event_id):
                    trace_status = "cancelled"
                    error_code = "access_revoked" if revoked else "message_recalled"
                    if run_started:
                        self.session_store.mark_run_cancelled(
                            run_id,
                            _timestamp(self._now()),
                            reason=error_code,
                        )
                    self.session_store.mark_event_cancelled(message.event_id)
                elif run_started:
                    trace_status = "interrupted"
                    error_code = "interrupted"
                    self.session_store.mark_run_interrupted(
                        run_id,
                        _timestamp(self._now()),
                    )
                    # Leave the event in ``processing`` so the next service
                    # start can move it back to ``queued`` and recover it.
                raise
            except LumonError as exc:
                trace_status = "failed"
                error_code = _error_code(exc)
                failure_diagnostic = _safe_error_diagnostic(stage, exc)
                agent_name = runner.display_name if runner else "Agent CLI"
                async with trace.span(
                    "feishu.reply",
                    metadata={"reply_type": "failure"},
                ) as reply_span:
                    delivered = await self._send(
                        message,
                        _failure_message(error_code, agent_name=agent_name),
                    )
                    reply_metadata = _reply_metadata(delivered)
                    reply_span.update(metadata=reply_metadata)
                    trace.update(metadata=reply_metadata)
                    if not delivered:
                        reply_failed = True
                        trace_error_code = "feishu_reply_failed"
                completed = True
            except Exception as exc:
                trace_status = "failed"
                error_code = "agent_unexpected_error"
                failure_diagnostic = _safe_error_diagnostic(stage, exc)
                agent_name = runner.display_name if runner else "Agent CLI"
                async with trace.span(
                    "feishu.reply",
                    metadata={"reply_type": "failure"},
                ) as reply_span:
                    delivered = await self._send(
                        message,
                        _failure_message(error_code, agent_name=agent_name),
                    )
                    reply_metadata = _reply_metadata(delivered)
                    reply_span.update(metadata=reply_metadata)
                    trace.update(metadata=reply_metadata)
                    if not delivered:
                        reply_failed = True
                        trace_error_code = "feishu_reply_failed"
                completed = True
            finally:
                try:
                    await self._remove_typing_reaction(message, typing_reaction_id)
                    if completed:
                        ended_at = _timestamp(self._now())
                        if status in {"failed", "timed_out"} and workspace_path is not None:
                            error_log = _write_agent_error_log(
                                workspace=workspace_path,
                                run_id=run_id,
                                event_id=message.event_id,
                                status=status,
                                error_code=error_code,
                                return_code=result_return_code,
                                diagnostic=failure_diagnostic,
                                logged_at=ended_at,
                            )
                            if error_log is not None:
                                failure_diagnostic = f"workspace_error_log:{error_log}"
                                trace.update(metadata={"error_log": error_log})
                            elif failure_diagnostic is not None:
                                failure_diagnostic = "workspace_error_log_unavailable"
                        self.session_store.record_result(
                            AgentRunResult(
                                run_id=run_id,
                                event_id=message.event_id,
                                conversation_key=message.conversation_key,
                                workspace_id=workspace_id,
                                status=status,
                                started_at=started_at,
                                ended_at=ended_at,
                                final_text=final_text,
                                agent_provider=agent_provider,
                                error_code=error_code,
                                session_id=session_id,
                                flow_id=flow_id,
                                prompt_text=prompt if run_started else None,
                                failure_diagnostic=failure_diagnostic,
                                trace_url=trace_url,
                            )
                        )
                finally:
                    trace.finish(
                        status=trace_status,
                        error_code=trace_error_code or error_code,
                        final_text=final_text,
                    )

    async def _run_with_steering(
        self,
        runner: AgentRunner,
        builder: WorkspaceContextBuilder,
        context: WorkspaceContext,
        message: InboundMessage,
        session_id: str,
        prompt: str,
        resume_session_id: str | None,
        images: tuple[Path, ...],
        image_directory: Path,
        on_progress: ProgressCallback,
        on_event: AgentEventCallback,
    ) -> AgentResult:
        policy = steering_policy(message.user_text)
        if policy == "resume" and not self.session_store.is_current_write_control(
            session_id, message.event_id
        ):
            policy = "pause"
        if policy != "resume" and self.session_store.writes_paused(session_id):
            policy = "pause"
        control = SteeringControl(policy)
        active = _ActiveExecution(control, message, session_id, context, builder, image_directory)
        self._active_executions[message.conversation_key] = active
        # Adopt follow-ups received during context and image preparation, before run().
        for waiting in tuple(self._waiting_messages.values()):
            if waiting.conversation_key != message.conversation_key:
                continue
            queued_task = self._tasks_by_event.get(waiting.event_id)
            if queued_task is not None:
                queued_task.cancel()
            self._waiting_messages.pop(waiting.event_id, None)
            self._schedule(waiting, session_id)
        try:
            if not self.session_store.access.permits(self._access_app_id(), message):
                raise _AccessRevoked
            result = await runner.run(
                context.path,
                prompt,
                agent_session_id=resume_session_id,
                images=images,
                on_progress=on_progress,
                on_event=on_event,
                control=control,
            )
            if policy == "resume" and result.status == "succeeded":
                self.session_store.confirm_write_resume(session_id, message.event_id)
            return result
        finally:
            control.close()
            self._active_executions.pop(message.conversation_key, None)
            await asyncio.gather(*active.followups, return_exceptions=True)
            self._steered_parents = {
                event: parent
                for event, parent in self._steered_parents.items()
                if parent.event_id != message.event_id
            }

    async def _steer_message(self, message: InboundMessage, active: _ActiveExecution) -> None:
        try:
            if self.session_store.is_cancellation_requested(message.event_id):
                self.session_store.mark_event_cancelled(message.event_id)
                return
            if not self._can_execute(message):
                return
            builder = active.builder
            policy = steering_policy(message.user_text)
            if policy == "resume" and not self.session_store.is_current_write_control(
                active.session_id, message.event_id
            ):
                policy = "pause"
            images: tuple[Path, ...] = ()
            prompt = builder.build_resume_prompt(
                message.text,
                channel_context=message.channel_context,
                include_repository_guidance=False,
                capability_briefs=active.context.capability_briefs,
            )
            # Safety commands reach interrupt before slow/failed attachment downloads.
            if policy is None:
                destination = active.image_directory / uuid4().hex
                destination.mkdir()
                references = await self._read_message_context(message, destination)
                prompt = _append_reference_context(
                    prompt,
                    references,
                    user_message=message.text,
                )
                images = references.images
            if not self._can_execute(message):
                return
            receipt = active.control.submit(SteeringInput(prompt, images, policy))
            if receipt is None and policy is not None:
                # Never let a saturated ordinary-input queue delay a stop request.
                parent = self._tasks_by_event.get(active.message.event_id)
                if parent is not None:
                    parent.cancel()
            if receipt is None or not await receipt:
                self._schedule(message, active.session_id, steer=False)
                return
            self.session_store.record_message(
                Message(
                    conversation_key=message.conversation_key,
                    direction="inbound",
                    message_id=message.message_id,
                    workspace_id=active.context.workspace_id,
                    text=message.text,
                    created_at=_timestamp(self._now()),
                    session_id=active.session_id,
                )
            )
            self.session_store.mark_event_status(message.event_id, "merged")
            if policy == "resume":
                self.session_store.confirm_write_resume(active.session_id, message.event_id)
            if self._channel is not None:
                try:
                    await asyncio.wait_for(self._channel.add_got_it(message.message_id), timeout=5)
                except (AgentRuntimeError, TimeoutError):
                    logger.warning("Unable to acknowledge steering with a Feishu reaction.")
        except (LumonError, OSError):
            self.session_store.mark_event_status(message.event_id, "failed")
            await self._send(message, "追加訊息未能送入任務，請重試；若要停止操作，請輸入 /pause。")

    async def _send(self, message: InboundMessage, text: str) -> bool:
        if self._channel is None:
            return False
        try:
            await self._channel.reply(message, sanitize_output(text))
        except AgentRuntimeError:
            return False
        return True

    async def _read_message_context(
        self,
        message: InboundMessage,
        destination: Path,
    ) -> ReferenceContext:
        if self._channel is None:
            raise AgentRuntimeError("Agent runtime is not ready.")
        images: list[Path] = []
        evidence: list[ChatAttachmentEvidence] = []
        for index, attachment in enumerate((*message.images, *message.files), start=1):
            # Distinct uploads can have the same filename.
            directory = destination / str(index)
            directory.mkdir()
            is_image = isinstance(attachment, InboundImage)
            try:
                if is_image:
                    path = await self._channel.download_image(message, attachment, directory)
                else:
                    path = await self._channel.download_file(message, attachment, directory)
            except AgentRuntimeError:
                path = None
            if is_image and path is not None:
                images.append(path)
                continue
            label = "Image" if is_image else "File"
            name = attachment.file_name or (path.name if path is not None else f"{label} {index}")
            kind = "chat_image" if is_image else "chat_file"
            evidence.append(ChatAttachmentEvidence(kind, name, path))

        references = await read_reference_context(
            message, image_directory=destination, chat_attachments=tuple(evidence)
        )
        return replace(references, images=(*images, *references.images))

    async def _add_typing_reaction(self, message: InboundMessage) -> str | None:
        if self._channel is None:
            return None
        try:
            return await self._channel.add_typing(message.message_id)
        except AgentRuntimeError:
            return None

    async def _remove_typing_reaction(
        self,
        message: InboundMessage,
        reaction_id: str | None,
    ) -> None:
        if self._channel is None or reaction_id is None:
            return
        try:
            await self._channel.remove_typing(message.message_id, reaction_id)
        except AgentRuntimeError:
            return

    def _raise_if_cancellation_requested(self, event_id: str) -> None:
        if self.session_store.is_cancellation_requested(event_id):
            raise asyncio.CancelledError

    async def _shutdown_tasks(self) -> None:
        self._stopping = True
        tasks = tuple(self._tasks)
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._tasks_by_event.clear()
        self._waiting_messages.clear()

    def _start_trace(
        self,
        *,
        run_id: str,
        session_id: str,
        event_id: str,
        sender_id: str,
        chat_type: str,
        workspace_id: UUID | None,
        provider: str,
        model: str,
        reasoning_effort: str,
        input_text: str,
    ) -> AgentTrace:
        telemetry = self._telemetry or NoopAgentTelemetry()
        try:
            return telemetry.start_trace(
                run_id=run_id,
                session_id=session_id,
                event_id=event_id,
                sender_id=sender_id,
                chat_type=chat_type,
                workspace_id=workspace_id,
                provider=provider,
                model=model,
                reasoning_effort=reasoning_effort,
                input_text=input_text,
            )
        except Exception as exc:
            logger.warning("Agent telemetry start failed (%s).", type(exc).__name__)
            return NoopAgentTelemetry().start_trace(
                run_id=run_id,
                session_id=session_id,
                event_id=event_id,
                sender_id=sender_id,
                chat_type=chat_type,
                workspace_id=workspace_id,
                provider=provider,
                model=model,
                reasoning_effort=reasoning_effort,
                input_text=input_text,
            )

    def _shutdown_telemetry(self) -> None:
        if self._telemetry_shutdown:
            return
        self._telemetry_shutdown = True
        if self._telemetry is not None:
            self._release_telemetry(self._telemetry)

    def _task_finished(self, task: asyncio.Task[None]) -> None:
        self._tasks.discard(task)
        for event_id, registered_task in tuple(self._tasks_by_event.items()):
            if registered_task is task:
                self._tasks_by_event.pop(event_id, None)
        if not task.cancelled():
            task.exception()


class _ProgressReporter:
    """Throttle runner events so a busy Agent turn does not spam Feishu."""

    def __init__(self, channel: AgentFeishuChannel, message: InboundMessage) -> None:
        self.channel = channel
        self.message = message
        self.last_sent = 0.0
        self.sent = 0
        self._sent_phases: set[ProgressPhase] = set()

    async def notify(self, progress: AgentProgress) -> None:
        if not progress.notify_requested or progress.phase in self._sent_phases:
            return
        now = time.monotonic()
        if self.sent >= 2 or (self.sent and now - self.last_sent < 3.0):
            return
        text = sanitize_output(progress.message).strip()
        if not text or len(text) > 60:
            return
        self._sent_phases.add(progress.phase)
        self.sent += 1
        self.last_sent = now
        try:
            await self.channel.reply(self.message, sanitize_output(text))
        except AgentRuntimeError:
            return


class _OpenTraceSpan:
    def __init__(
        self,
        manager: AbstractAsyncContextManager[TraceSpan],
        span: TraceSpan,
        started_at: float,
    ) -> None:
        self.manager = manager
        self.span = span
        self.started_at = started_at


class _CodexTraceObserver:
    """Turn Codex activities into bounded, nested Langfuse observations."""

    def __init__(self, parent: TraceSpan) -> None:
        self._parent = parent
        self._open_operations: dict[str, _OpenTraceSpan] = {}
        self._open_phase: tuple[str, _OpenTraceSpan] | None = None
        self._sequence = 0

    async def observe(self, event: AgentEvent) -> None:
        try:
            if event.kind == "progress":
                await self._observe_progress(event)
            elif event.kind in {"command_execution", "file_change"}:
                await self._observe_operation(event)
        except Exception as exc:
            logger.warning("Agent activity telemetry failed (%s).", type(exc).__name__)

    async def close(self, *, status: str) -> None:
        try:
            if self._open_phase is not None:
                _phase, observation = self._open_phase
                await self._finish(
                    observation,
                    status=status,
                    duration_source="wall_clock",
                )
                self._open_phase = None
            for key, observation in tuple(self._open_operations.items()):
                await self._finish(
                    observation,
                    status=status,
                    duration_source="wall_clock",
                )
                self._open_operations.pop(key, None)
        except Exception as exc:
            logger.warning("Agent activity telemetry close failed (%s).", type(exc).__name__)

    async def _observe_progress(self, event: AgentEvent) -> None:
        phase = _bounded_label(event.phase or "unknown")
        if self._open_phase is None or self._open_phase[0] != phase:
            if self._open_phase is not None:
                _previous_phase, previous = self._open_phase
                await self._finish(
                    previous,
                    status="completed",
                    duration_source="wall_clock",
                )
            observation = await self._start(
                "codex.phase",
                as_type="span",
                metadata={"phase": phase, "status": "running"},
            )
            self._open_phase = (phase, observation)
        if event.text:
            self._open_phase[1].span.update(
                output_text=_bounded_content(event.text),
                metadata={"phase_message": _bounded_label(event.text)},
            )

    async def _observe_operation(self, event: AgentEvent) -> None:
        key = event.operation_id or event.command or self._next_key(event.kind)
        name = "codex.command" if event.kind == "command_execution" else "codex.file_change"
        if event.lifecycle == "started":
            previous = self._open_operations.pop(key, None)
            if previous is not None:
                await self._finish(
                    previous,
                    status="replaced",
                    duration_source="wall_clock",
                )
            self._open_operations[key] = await self._start(
                name,
                as_type="tool" if event.kind == "command_execution" else "span",
                metadata=self._operation_metadata(event, status="running"),
            )
            self._update_content(self._open_operations[key].span, event)
            return
        if event.lifecycle == "completed":
            observation = self._open_operations.pop(key, None)
            if observation is not None:
                await self._finish(
                    observation,
                    event=event,
                    status=event.status or "completed",
                    duration_source="wall_clock",
                )
                return
        observation = await self._start(
            name,
            as_type="tool" if event.kind == "command_execution" else "span",
            metadata=self._operation_metadata(event, status=event.status or "observed"),
        )
        self._update_content(observation.span, event)
        await self._finish(
            observation,
            status=event.status or "observed",
            duration_source="event_only",
        )

    async def _start(
        self,
        name: str,
        *,
        as_type: ObservationType,
        metadata: TelemetryMetadata,
    ) -> _OpenTraceSpan:
        manager = self._parent.span(name, as_type=as_type, metadata=metadata)
        span = await manager.__aenter__()
        return _OpenTraceSpan(manager, span, time.monotonic())

    async def _finish(
        self,
        observation: _OpenTraceSpan,
        *,
        event: AgentEvent | None = None,
        status: str,
        duration_source: str,
    ) -> None:
        metadata: dict[str, str | int | bool] = {
            "status": _bounded_label(status),
            "duration_ms": max(0, int((time.monotonic() - observation.started_at) * 1000)),
            "duration_source": duration_source,
        }
        if event is not None:
            metadata.update(self._operation_metadata(event, status=status))
            self._update_content(observation.span, event)
        observation.span.update(metadata=metadata)
        await observation.manager.__aexit__(None, None, None)

    def _update_content(self, span: TraceSpan, event: AgentEvent) -> None:
        span.update(
            input_text=_bounded_content(event.command),
            output_text=_bounded_content(event.output or event.text),
        )

    def _operation_metadata(self, event: AgentEvent, *, status: str) -> dict[str, str | int | bool]:
        metadata: dict[str, str | int | bool] = {
            "lifecycle": event.lifecycle,
            "status": _bounded_label(status),
        }
        if event.operation_id:
            metadata["operation_id"] = _bounded_label(event.operation_id)
        if event.exit_code is not None:
            metadata["exit_code"] = event.exit_code
        return metadata

    def _next_key(self, kind: str) -> str:
        self._sequence += 1
        return f"{kind}-{self._sequence}"


def _bounded_label(value: str, limit: int = 120) -> str:
    safe = sanitize_output(value).strip()
    if len(safe) <= limit:
        return safe
    return safe[: limit - 1] + "…"


def _bounded_content(value: str | None, limit: int = _CODEX_TRACE_CONTENT_LIMIT) -> str | None:
    if not value:
        return None
    safe = sanitize_output(value)
    if len(safe) <= limit:
        return safe
    return safe[: limit - 1] + "…"


def _failure_message(
    error_code: str | None,
    *,
    status: AgentRunStatus | None = None,
    agent_name: str = "Agent CLI",
) -> str:
    if error_code == AgentErrorCode.TIMEOUT.value or status == "timed_out":
        return f"{agent_name} 处理超时了。请稍后重试，或先运行 `lumon agent doctor` 检查本机环境。"
    if error_code == AgentErrorCode.CLI_NOT_FOUND.value:
        return (
            f"找不到当前配置的 Agent CLI（{agent_name}）。"
            "请安装并登录后，再运行 `lumon agent doctor`。"
        )
    if error_code == AgentErrorCode.EMPTY_RESULT.value:
        return "Agent 没有得到可用回答。请稍后重试。"
    if error_code == AgentErrorCode.SESSION_UNAVAILABLE.value:
        return f"旧的 {agent_name} 会话已无法续接。请再发一次，Agent 会带上已保存的聊天记录继续。"
    return "Agent 暂时无法完成这次请求。请运行 `lumon agent doctor` 检查配置和运行环境。"


def _error_code(error: LumonError) -> str:
    if isinstance(error, AgentConfigError):
        return "agent_configuration_invalid"
    if isinstance(error, AgentRuntimeError):
        return "agent_runtime_error"
    return "agent_error"


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).isoformat()


def _safe_error_diagnostic(stage: str, error: Exception) -> str:
    """Describe an exception without retaining its message or user data."""

    frames = traceback.extract_tb(error.__traceback__)
    location = ""
    if frames:
        frame = frames[-1]
        location = f":{Path(frame.filename).name}:{frame.name}:{frame.lineno}"
    return f"{stage}:{type(error).__name__}{location}"


def _write_agent_error_log(
    *,
    workspace: Path,
    run_id: str,
    event_id: str,
    status: AgentRunStatus,
    error_code: str | None,
    return_code: int | None,
    diagnostic: str | None,
    logged_at: str,
) -> str | None:
    """Persist one redacted Agent failure log and return its Workspace path."""

    layout = WorkspaceLayout.from_root(workspace)
    directory = layout.control_dir / "logs" / "agent-errors"
    path = directory / f"{run_id}.log"
    safe_diagnostic = sanitize_output(diagnostic or "").strip()
    if len(safe_diagnostic) > _AGENT_ERROR_LOG_LIMIT:
        safe_diagnostic = safe_diagnostic[: _AGENT_ERROR_LOG_LIMIT - 1] + "…"
    if not safe_diagnostic:
        safe_diagnostic = "No provider diagnostic was captured."
    content = "\n".join(
        (
            "Lumon Agent error",
            f"logged_at: {logged_at}",
            f"run_id: {run_id}",
            f"event_id: {event_id}",
            f"status: {status}",
            f"error_code: {error_code or 'unknown'}",
            f"return_code: {return_code if return_code is not None else 'none'}",
            "",
            "diagnostic:",
            safe_diagnostic,
            "",
        )
    )
    temporary: Path | None = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        directory.chmod(0o700)
        descriptor, temporary_name = tempfile.mkstemp(prefix=f".{run_id}.", dir=directory)
        temporary = Path(temporary_name)
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        path.chmod(0o600)
        return str(path.relative_to(layout.root))
    except OSError as exc:
        logger.warning("Unable to write Agent error log (%s).", type(exc).__name__)
        return None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _reply_metadata(delivered: bool) -> dict[str, str | bool]:
    metadata: dict[str, str | bool] = {"delivered": delivered}
    if not delivered:
        metadata["error_code"] = "feishu_reply_failed"
    return metadata


def _append_reference_context(
    prompt: str,
    references: ReferenceContext,
    *,
    user_message: str,
) -> str:
    if (references.text or references.images) and not has_feishu_source_markers(user_message):
        prompt = f"{prompt}\n\n{feishu_source_rules_text()}"
    return f"{prompt}\n\n{references.text}" if references.text else prompt


def _strip_draft_tags(text: str) -> str:
    """Hide legacy draft delimiters in conversations resumed from 2.7.2."""

    if "<lumon-draft>" not in text and "</lumon-draft>" not in text:
        return text
    return text.replace("<lumon-draft>", "").replace("</lumon-draft>", "").strip()


def _validated_flow(flow_id: str | None, context: WorkspaceContext) -> FlowBrief | None:
    """Recognize currently enabled Workspace flows."""

    if not isinstance(flow_id, str) or not flow_id.strip():
        return None
    normalized = flow_id.strip()
    for flow in FlowCatalog(context.path).discover().enabled:
        if flow.flow_id == normalized:
            return flow.flow_brief
    return None
