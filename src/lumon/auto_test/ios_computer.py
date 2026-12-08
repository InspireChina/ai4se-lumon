"""Use the iOS computer-use skill on a test-owned simulator."""

from __future__ import annotations

import asyncio
import json
import shutil
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from lumon.auto_test.config import TargetSetup
from lumon.auto_test.drivers import Screen, UiAction
from lumon.auto_test.process import build_environment, command, owned_process
from lumon.errors import PreflightError

_VERSION = "2.7.0"
IOS_TOOLS = (
    "snapshot_ui",
    "touch",
    "type_text",
    "swipe",
    "drag",
    "gesture",
    "key_press",
    "key_sequence",
    "wait_for_ui",
    "screenshot",
)


@dataclass(frozen=True, slots=True)
class IosComputerUse:
    executable: Path
    axe: Path
    simulator_id: str

    def server_config(self) -> dict[str, object]:
        return {
            "command": str(self.executable),
            "args": ["mcp"],
            "enabled_tools": list(IOS_TOOLS),
            "env": {
                "XCODEBUILDMCP_SIMULATOR_ID": self.simulator_id,
                "XCODEBUILDMCP_ENABLED_WORKFLOWS": "ui-automation",
                "XCODEBUILDMCP_SENTRY_DISABLED": "true",
            },
        }


async def prepare_ios_computer_use(simulator_id: str) -> IosComputerUse:
    npx = shutil.which("npx")
    if npx is None:
        raise PreflightError("Install Node.js and npx to use the iOS computer-use skill.")
    output = await command(
        (npx, "--yes", f"--package=xcodebuildmcp@{_VERSION}", "--", "which", "xcodebuildmcp"),
        label="Prepare the iOS computer-use skill",
        read=True,
        timeout=300,
        max_output=4096,
    )
    executable = Path(output.decode().strip())
    package = executable.resolve().parent.parent
    axe = package / "bundled" / "axe"
    try:
        metadata: object = json.loads((package / "package.json").read_bytes())
    except (OSError, ValueError) as exc:
        raise PreflightError("The iOS computer-use skill is unavailable.") from exc
    if (
        not isinstance(metadata, dict)
        or cast(dict[str, object], metadata).get("name") != "xcodebuildmcp"
        or cast(dict[str, object], metadata).get("version") != _VERSION
        or not executable.is_file()
        or not axe.is_file()
    ):
        raise PreflightError("The iOS computer-use skill is unavailable.")
    return IosComputerUse(executable, axe, simulator_id)


class IosScreen(Screen):
    def __init__(self, computer: IosComputerUse, app_pid: int, directory: Path) -> None:
        super().__init__()
        self.computer = computer
        self.app_pid = app_pid
        self.directory = directory
        self._root: dict[str, object] = {}

    async def require_target(self) -> None:
        for attempt in range(4):
            try:
                self._root = await self._read_root()
                return
            except PreflightError:
                if attempt == 3:
                    raise
                await asyncio.sleep(0.5)

    async def _read_root(self) -> dict[str, object]:
        output = await command(
            (str(self.computer.axe), "describe-ui", "--udid", self.computer.simulator_id),
            label="Read the iOS test screen",
            read=True,
            timeout=20,
            max_output=8 * 1024 * 1024,
        )
        try:
            hierarchy: object = json.loads(output)
        except ValueError as exc:
            raise PreflightError("The iOS computer-use skill returned an invalid screen.") from exc
        if isinstance(hierarchy, list):
            for entry in cast(list[object], hierarchy):
                if (
                    isinstance(entry, dict)
                    and cast(dict[str, object], entry).get("pid") == self.app_pid
                ):
                    root = cast(dict[str, object], entry)
                    if _bounds(root.get("frame")) is None:
                        raise PreflightError("The iOS test screen has invalid bounds.")
                    return root
        raise PreflightError("The configured iOS QA app is no longer in the foreground.")

    async def capture(self) -> bytes:
        with TemporaryDirectory(prefix="ios-screenshot-", dir=self.directory) as directory:
            path = Path(directory) / "screen.png"
            await command(
                ("xcrun", "simctl", "io", self.computer.simulator_id, "screenshot", str(path)),
                label="Capture the iOS test screen",
                timeout=20,
            )
            try:
                return path.read_bytes()
            except OSError as exc:
                raise PreflightError("The iOS test screenshot is unavailable.") from exc

    async def apply(self, action: UiAction) -> None:
        del action
        raise PreflightError("Use the iOS computer-use skill for simulator actions.")

    async def element(
        self, selector: str, *, read_text: bool, wait: bool = True
    ) -> tuple[bool, str]:
        del wait
        match = self._element(selector)
        if match is None:
            return False, ""
        value = match.get("AXValue") or match.get("AXLabel") or ""
        return True, str(value).strip() if read_text else ""

    def _element(self, selector: str) -> dict[str, object] | None:
        matches: list[dict[str, object]] = []
        pending: list[dict[str, object]] = [self._root]
        while pending:
            node = pending.pop()
            selected = node.get("AXUniqueId") == selector or node.get("AXLabel") == selector
            if selected and _visible(node, self._root):
                matches.append(node)
            children = node.get("children")
            if isinstance(children, list):
                pending.extend(
                    cast(dict[str, object], child)
                    for child in cast(list[object], children)
                    if isinstance(child, dict)
                )
        if len(matches) > 1:
            raise PreflightError("The iOS assertion selector matches more than one element.")
        return matches[0] if matches else None

    async def setup_step(self, step: TargetSetup, value: str) -> None:
        async with asyncio.timeout(15):
            element = self._element(step.selector)
            while element is None:
                await asyncio.sleep(0.25)
                await self.require_target()
                element = self._element(step.selector)
        if step.action == "wait":
            return
        selector_kind = "--id" if element.get("AXUniqueId") == step.selector else "--label"
        await command(
            (
                str(self.computer.axe),
                "tap",
                selector_kind,
                step.selector,
                "--tap-style",
                "physical",
                "--udid",
                self.computer.simulator_id,
            ),
            label="Focus the iOS test control",
            timeout=20,
        )
        if step.action == "fill":
            await self._fill(value)

    async def _fill(self, value: str) -> None:
        if len(value) > 4096 or any(not 32 <= ord(char) <= 126 for char in value):
            raise PreflightError("The iOS computer-use keyboard needs US keyboard characters.")
        await command(
            (
                str(self.computer.axe),
                "key-combo",
                "--modifiers",
                "227",
                "--key",
                "4",
                "--udid",
                self.computer.simulator_id,
            ),
            label="Select the iOS test field",
            timeout=20,
        )
        async with (
            asyncio.timeout(180),
            owned_process(
                (str(self.computer.axe), "type", "--stdin", "--udid", self.computer.simulator_id),
                write=True,
                environment=build_environment(),
            ) as process,
        ):
            assert process.stdin is not None
            process.stdin.write(value.encode("ascii"))
            await process.stdin.drain()
            process.stdin.close()
            if await process.wait() != 0:
                raise PreflightError("The iOS computer-use skill could not fill the test field.")


def _visible(node: dict[str, object], root: dict[str, object]) -> bool:
    frame = _bounds(node.get("frame"))
    screen = _bounds(root.get("frame"))
    if frame is None or screen is None:
        return False
    x, y, width, height = frame
    screen_x, screen_y, screen_width, screen_height = screen
    return (
        x < screen_x + screen_width
        and y < screen_y + screen_height
        and x + width > screen_x
        and y + height > screen_y
    )


def _bounds(frame: object) -> tuple[float, float, float, float] | None:
    if not isinstance(frame, dict):
        return None
    bounds = cast(dict[str, object], frame)
    x, y = bounds.get("x", 0), bounds.get("y", 0)
    width, height = bounds.get("width"), bounds.get("height")
    if not (
        isinstance(x, (int, float))
        and isinstance(y, (int, float))
        and isinstance(width, (int, float))
        and isinstance(height, (int, float))
        and width > 0
        and height > 0
    ):
        return None
    return x, y, width, height
