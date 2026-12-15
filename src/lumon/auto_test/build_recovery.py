"""Bound recovery to the failed build command and its child process environment."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import mkdtemp
from typing import Literal

from lumon.auto_test.process import CommandFailed, build_environment

BuildAction = Literal["utf8", "fresh_cache", "fresh_tmp", "serial", "wait", "stop"]
BuildAdvisor = Callable[[str, str, tuple[BuildAction, ...]], Awaitable[BuildAction]]
_UTF8 = "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8"


@dataclass(slots=True)
class BuildRecovery:
    scratch: Path
    advise: BuildAdvisor | None
    environment: dict[str, str] = field(default_factory=build_environment, init=False)
    tried: list[BuildAction] = field(default_factory=list[BuildAction], init=False)

    def __post_init__(self) -> None:
        # launchd often supplies no locale. Ruby otherwise treats paths as binary.
        if not self.environment.get("LANG"):
            self.environment["LANG"] = _UTF8

    async def recover(self, label: str, failure: CommandFailed) -> BuildAction:
        if failure.code <= 0 or failure.code >= 128 or len(self.tried) >= 2:
            return "stop"
        evidence = failure.diagnostics
        if self._needs_utf8(evidence):
            action: BuildAction = "utf8"
        elif self.advise:
            action = await self.advise(label, evidence, tuple(self.tried))
        else:
            return "stop"
        if action == "stop" or action in self.tried:
            return "stop"
        if action == "wait":
            await asyncio.sleep(3)
        else:
            changes = self._changes(action)
            if all(self.environment.get(key) == item for key, item in changes.items()):
                return "stop"
            self.environment.update(changes)
        self.tried.append(action)
        return action

    def _needs_utf8(self, evidence: str) -> bool:
        locale = self.environment.get("LC_ALL") or self.environment["LANG"]
        if "utf8" in locale.lower().replace("-", ""):
            return False
        return "ASCII-8BIT" in evidence or "UTF-8 encoding" in evidence

    def _changes(self, action: BuildAction) -> dict[str, str]:
        if action == "utf8":
            return {"LANG": _UTF8, "LC_ALL": _UTF8}
        if action == "serial":
            return {"CMAKE_BUILD_PARALLEL_LEVEL": "1", "BUNDLE_JOBS": "1", "MAKEFLAGS": "-j1"}
        if action == "fresh_tmp":
            return {"TMPDIR": mkdtemp(dir=self.scratch, prefix="tmp-")}
        if action == "fresh_cache":
            cache = Path(mkdtemp(dir=self.scratch, prefix="cache-"))
            return {
                "XDG_CACHE_HOME": str(cache),
                "npm_config_cache": str(cache / "npm"),
                "YARN_CACHE_FOLDER": str(cache / "yarn"),
            }
        return {}
