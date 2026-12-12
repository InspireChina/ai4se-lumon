"""Translate the two Codex event formats to execution-local token deltas."""

from __future__ import annotations

import re
import time
from typing import cast

from lumon.usage import Tokens, Turn, start_turn

_TOOLS = {
    "commandExecution",
    "mcpToolCall",
    "dynamicToolCall",
    "webSearch",
    "fileChange",
    "command_execution",
    "mcp_tool_call",
    "dynamic_tool_call",
    "web_search",
    "file_change",
}


def _object(raw: object) -> dict[str, object]:
    return cast(dict[str, object], raw) if isinstance(raw, dict) else {}


def _counter(raw: object) -> int | None:
    if type(raw) is int and 0 <= raw <= 2**53 - 1:
        return raw
    return None


def _tokens(raw: object) -> Tokens | None:
    fields = _object(raw)
    sent = _counter(fields.get("inputTokens", fields.get("input_tokens")))
    output = _counter(fields.get("outputTokens", fields.get("output_tokens")))
    cached = _counter(fields.get("cachedInputTokens", fields.get("cached_input_tokens", 0)))
    reasoning = _counter(
        fields.get("reasoningOutputTokens", fields.get("reasoning_output_tokens", 0))
    )
    writes = _counter(
        fields.get("cacheWriteInputTokens", fields.get("cache_write_input_tokens", 0))
    )
    if sent is None or output is None or cached is None or reasoning is None or writes is None:
        return None
    if cached > sent or reasoning > output:
        return None
    return Tokens(input=sent, output=output, cached=cached, reasoning=reasoning, cache_write=writes)


def _add(previous: Tokens | None, delta: Tokens) -> Tokens:
    if previous is None:
        return delta
    return Tokens(
        input=previous.input + delta.input,
        cached=previous.cached + delta.cached,
        output=previous.output + delta.output,
        reasoning=previous.reasoning + delta.reasoning,
        cache_write=previous.cache_write + delta.cache_write,
    )


def _item(turn: Turn, raw: object, started: bool) -> None:
    item = _object(raw)
    identifier = item.get("id")
    if isinstance(identifier, str) and str(item.get("type")) in _TOOLS:
        turn.tool(identifier, started=started)


def cli_usage(turn: Turn, event: str, payload: dict[str, object]) -> None:
    if event in ("item.started", "item.completed"):
        _item(turn, payload.get("item"), event == "item.started")
    elif event == "turn.started":
        turn.started = time.monotonic()
    elif event in ("turn.completed", "turn.failed"):
        turn.tokens = _tokens(payload.get("usage")) or turn.tokens
        turn.finished = time.monotonic()


class RpcUsage:
    """One reader per RPC connection. Ignore replayed totals on resumed threads."""

    def __init__(self) -> None:
        self.turn: Turn | None = None
        self.thread_id: str | None = None
        self.turn_id: str | None = None
        self.previous: Tokens | None = None
        self._early: list[tuple[str, Tokens, Tokens | None]] = []

    def start(self, thread_id: object) -> None:
        if not isinstance(thread_id, str):
            return
        if self.thread_id != thread_id:
            self.previous = None
        self.thread_id = thread_id
        self.turn_id = None
        self._early.clear()
        self.turn = start_turn()

    def bind(self, raw: object) -> None:
        identifier = _object(raw).get("id")
        if self.turn is None or not isinstance(identifier, str):
            return
        self.turn_id = identifier
        for turn_id, total, last in self._early:
            if turn_id == identifier:
                self._update(self.turn, total, last)
        self._early.clear()

    def observe(self, message: dict[str, object]) -> None:
        turn = self.turn
        if turn is None:
            return
        params = _object(message.get("params"))
        if params.get("threadId") != self.thread_id:
            return
        method = message.get("method")
        turn_id = params.get("turnId") or _object(params.get("turn")).get("id")
        if not isinstance(turn_id, str):
            return
        if method == "thread/tokenUsage/updated":
            usage = _object(params.get("tokenUsage"))
            total = _tokens(usage.get("total"))
            if total is None:
                return
            last = _tokens(usage.get("last"))
            if self.turn_id is None and len(self._early) < 200:
                # Notifications can precede the turn/start reply. Buffer counters only
                # until we can verify which turn actually belongs to this request.
                self._early.append((turn_id, total, last))
            elif turn_id == self.turn_id:
                self._update(turn, total, last)
            return
        if self.turn_id != turn_id or turn.finished is not None:
            return
        if method in ("item/started", "item/completed"):
            _item(turn, params.get("item"), method == "item/started")
        elif method == "model/rerouted":
            model = params.get("toModel")
            if isinstance(model, str) and re.fullmatch(r"[a-zA-Z0-9._-]{1,100}", model):
                turn.model = model
        elif method == "turn/completed":
            turn.finished = time.monotonic()

    def _update(self, turn: Turn, total: Tokens, last: Tokens | None) -> None:
        # 'last' is one model response, 'total' spans the entire conversation.
        # Start with only the new response. Subsequent snapshots can cover several calls.
        previous = self.previous
        if total == previous:
            return
        if previous is not None:
            delta = _tokens(
                {
                    "inputTokens": total.input - previous.input,
                    "cachedInputTokens": total.cached - previous.cached,
                    "outputTokens": total.output - previous.output,
                    "reasoningOutputTokens": total.reasoning - previous.reasoning,
                    "cacheWriteInputTokens": total.cache_write - previous.cache_write,
                }
            )
            if delta is None:
                return
            last = delta
        if last is not None:
            turn.tokens = _add(turn.tokens, last)
            self.previous = total
