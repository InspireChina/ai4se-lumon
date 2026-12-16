"""Use the iOS computer-use skill on a test-owned simulator."""

from __future__ import annotations

import asyncio
import base64
import json
import re
import shutil
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, cast
from urllib.parse import unquote, urlsplit

from pydantic import Field, ValidationError

from lumon.auto_test.codex_runner import AutoTestTool
from lumon.auto_test.config import TargetSetup, https_origin
from lumon.auto_test.diagnostics import Redact, RunLog
from lumon.auto_test.drivers import MAX_PNG_BYTES, Screen, UiAction, validated_png
from lumon.auto_test.ios_host import IosHost
from lumon.auto_test.ios_recovery import ScreenUnavailable, reconnect_screen
from lumon.auto_test.model import Record
from lumon.auto_test.process import (
    CommandFailed,
    CommandTimeout,
    build_environment,
    command,
    owned_process,
)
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


class _PreviewAction(Record):
    action: Literal["observe", "tap", "input", "wait"]
    label: str | None = Field(default=None, max_length=200)
    x: int | None = None
    y: int | None = None
    text: str | None = Field(default=None, max_length=500)


def approved_link(url: str, origins: tuple[str, ...], redact: Redact) -> bool:
    if not 1 <= len(url) <= 2048:
        return False
    try:
        if https_origin(url) not in origins or not urlsplit(url).netloc.isascii():
            return False
        decoded = unquote(url, errors="strict")
    except ValueError:
        return False
    # Never pass credentials, nested destinations or redaction markers to simctl.
    return (
        "[REDACTED]" not in decoded
        and redact(decoded) == decoded
        and not re.search(r"[\x00-\x1f\x7f\\]|%[0-9a-fA-F]{2}", decoded)
        and "//" not in decoded.partition("://")[2]
        and not re.search(
            r"(?i)(token|secret|password|passwd|auth|api[_-]?key|signature|session|credential)"
            r"\s*=",
            decoded,
        )
    )


async def open_qa_link(udid: str, url: str, origins: tuple[str, ...], redact: Redact) -> None:
    if not approved_link(url, origins, redact):
        raise PreflightError("Use a credential-free HTTPS link on an approved QA origin.")
    try:
        await command(
            ("xcrun", "simctl", "openurl", udid, url),
            label="Open the approved iOS QA link",
            timeout=15,
            redact=lambda _: "[REDACTED]",
        )
    except (PreflightError, TimeoutError) as exc:
        reason = "timed out" if isinstance(exc, (CommandTimeout, TimeoutError)) else "failed"
        raise PreflightError(f"iOS link {reason}. Do not repeat the action.") from exc


class _InvalidTap(PreflightError):
    """The agent can correct this target before dispatch."""


class _ForegroundPending(PreflightError):
    """The app may still be launching."""


async def simulator_png(udid: str, directory: Path) -> bytes:
    with TemporaryDirectory(prefix="ios-screenshot-", dir=directory) as folder:
        path = Path(folder) / "screen.png"
        await command(
            ("xcrun", "simctl", "io", udid, "screenshot", str(path)),
            label="Capture the iOS test screen",
            timeout=20,
        )
        try:
            with path.open("rb") as stream:
                return validated_png(stream.read(MAX_PNG_BYTES + 1))
        except OSError as exc:
            raise PreflightError("The iOS test screenshot is unavailable.") from exc


class IosScreen(Screen):
    def __init__(
        self,
        computer: IosComputerUse,
        app_pid: int,
        directory: Path,
        *,
        host: IosHost | None = None,
        log: RunLog | None = None,
    ) -> None:
        super().__init__()
        self.computer = computer
        self.app_pid = app_pid
        self.directory = directory
        self.host = host
        self.log = log
        self._reconnected = False
        self.preview_tapped = False
        self._root: dict[str, object] = {}

    async def require_target(self) -> None:
        await self._observe_with_recovery("foreground check", self._check_foreground)

    async def _check_foreground(self) -> None:
        for attempt in range(4):
            try:
                self._root = await self._read_root()
                return
            except _ForegroundPending:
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
            redact=lambda _: "[REDACTED]",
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
        raise _ForegroundPending("The configured iOS QA app is no longer in the foreground.")

    async def capture(self) -> bytes:
        return await simulator_png(self.computer.simulator_id, self.directory)

    async def capture_png(self) -> bytes:
        await self.require_target()
        return await self._observe_with_recovery("screenshot", self.capture)

    async def _observe_with_recovery[T](
        self,
        operation: Literal["foreground check", "screenshot"],
        observe: Callable[[], Awaitable[T]],
    ) -> T:
        try:
            return await observe()
        except (CommandTimeout, CommandFailed) as exc:
            failure = "timed out" if isinstance(exc, CommandTimeout) else "failed"
            reason = f"iOS {operation} {failure}"
            if self._reconnected:
                raise ScreenUnavailable(f"{reason} after reconnect.") from exc
            self._reconnected = True
            self.image_size = None
            if self.log:
                self.log.append(f"{reason}. Probe the owned simulator.\n")
        try:
            await reconnect_screen(self.computer.simulator_id, self.host)
        except ScreenUnavailable:
            raise
        except PreflightError as probe:
            raise PreflightError(f"{reason}. {probe}") from probe
        try:
            if operation == "screenshot":
                await self._check_foreground()
            return await observe()
        except (CommandTimeout, CommandFailed) as exc:
            raise ScreenUnavailable(f"{reason}. Reconnected but still cannot observe.") from exc

    async def apply(self, action: UiAction) -> None:
        del action
        raise PreflightError("Use the iOS computer-use skill for simulator actions.")

    def preview_tool(self, documents: Path) -> AutoTestTool:
        # Address the owned simulator directly. Closing a Device Hub window cannot
        # change the device, restart the app or lose an in-progress form.
        async def interact(arguments: object) -> dict[str, str]:
            try:
                request = _PreviewAction.model_validate(arguments)
            except ValidationError:
                return {"type": "inputText", "text": "Invalid action. Observe again."}
            if request.action in {"tap", "input"}:
                await self.require_target()
                try:
                    if request.action == "tap":
                        await self._tap(request)
                        self.preview_tapped = True
                    elif request.text:
                        await self._preview_input(documents, request.text)
                except (CommandTimeout, TimeoutError) as exc:
                    raise PreflightError("iOS input timed out. Do not repeat the action.") from exc
                except CommandFailed as exc:
                    raise PreflightError("iOS input failed. Do not repeat the action.") from exc
                except _InvalidTap:
                    return {"type": "inputText", "text": "Invalid tap target. Observe again."}
            await asyncio.sleep(1 if request.action == "wait" else 0.35)
            image = await self.screenshot()
            self.actions += 1
            return {
                "type": "inputImage",
                "imageUrl": "data:image/png;base64," + base64.b64encode(image).decode(),
            }

        return AutoTestTool(
            "test_screen",
            "Observe or wait. Tap by visible label or latest screenshot pixels. Focus a field "
            "before input. This replaces text synthetically. Confirm it on the next screen.",
            _PreviewAction.model_json_schema(),
            interact,
            60,
        )

    async def _tap(self, request: _PreviewAction) -> None:
        if request.label and self._element(request.label):
            await self.setup_step(TargetSetup(action="click", selector=request.label), "")
            return
        frame = _bounds(self._root.get("frame"))
        if (
            not frame
            or request.x is None
            or request.y is None
            or not self.image_size
            or not 0 <= request.x < self.image_size[0]
            or not 0 <= request.y < self.image_size[1]
        ):
            raise _InvalidTap("Observe the app and tap within the current screenshot.")
        x, y = self.point(request.x, request.y, (int(frame[2]), int(frame[3])))
        await command(
            (
                str(self.computer.axe),
                "tap",
                "-x",
                str(x),
                "-y",
                str(y),
                "--tap-style",
                "physical",
                "--udid",
                self.computer.simulator_id,
            ),
            label="Tap the isolated screen",
            timeout=15,
        )

    async def _preview_input(self, documents: Path, text: str) -> None:
        # Only the offline preview has a receiver. Never use a shared pasteboard.
        inbox = documents / "lumon-input"
        with TemporaryDirectory(dir=documents) as temp:
            pending = Path(temp) / "text"
            pending.write_text(text)
            pending.replace(inbox)
        try:
            for _ in range(12):
                await asyncio.sleep(0.25)
                if not inbox.exists():
                    # The next screenshot is the evidence. Some native controls expose
                    # placeholders instead of their value in the accessibility tree.
                    return
            raise TimeoutError("The focused input did not confirm the test value.")
        finally:
            inbox.unlink(missing_ok=True)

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
            raise _InvalidTap("The iOS assertion selector matches more than one element.")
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

    async def fill_focused_login(self, value: str) -> None:
        """Send a local QA value only to the owned app on this simulator."""
        await self.require_target()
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
