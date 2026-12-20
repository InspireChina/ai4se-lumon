"""Yield one scoped result at a time from the Story's execution turn."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from lumon.auto_test.prompts import render_prompt
from lumon.errors import PreflightError
from lumon.tools.codex_rpc import CodexRpc

if TYPE_CHECKING:
    from lumon.auto_test.codex_runner import AutoTestTool


@dataclass(slots=True)
class ExecutionTurn:
    """Hold a submit RPC open until Lumon has checked and saved its result."""

    turn_id: str | None = None
    pending: str | int | None = None
    number: int = 0
    calls: set[str] = field(default_factory=set[str])
    failed: bool = False

    def require_active(self) -> None:
        if self.failed:
            raise PreflightError("The Auto Test execution turn was interrupted.")

    def checkpoint(self, task: str, schema: dict[str, object]) -> str:
        self.require_active()
        self.number += 1
        return render_prompt(
            "execution.checkpoint",
            number=str(self.number),
            task=task,
            schema=json.dumps(schema, ensure_ascii=False, separators=(",", ":")),
        )

    async def resume(self, rpc: CodexRpc, prompt: str) -> None:
        if self.pending is None:
            raise PreflightError("Auto Test has no pending checkpoint.")
        items = [{"type": "inputText", "text": prompt}]
        await rpc.send({"id": self.pending, "result": {"success": True, "contentItems": items}})
        self.pending = None

    async def dispatch(
        self, request_id: str | int, arguments: dict[str, object], tool: AutoTestTool
    ) -> str | dict[str, str]:
        # A delayed action from an earlier screen must not operate on the next target.
        name = arguments.get("tool")
        prefix = f"{self.number}/"
        if not isinstance(name, str) or not name.startswith(prefix):
            return {
                "type": "inputText",
                "text": render_prompt("execution.stale", number=str(self.number)),
            }
        local = name.removeprefix(prefix)
        if local != "submit":
            return await tool.handle({**arguments, "tool": local})
        payload = arguments.get("arguments_json")
        if isinstance(payload, str) and len(payload) <= 1024 * 1024:
            try:
                if isinstance(json.loads(payload), dict):
                    self.pending = request_id
                    return payload
            except json.JSONDecodeError:
                pass
        return {"type": "inputText", "text": render_prompt("execution.invalid")}
