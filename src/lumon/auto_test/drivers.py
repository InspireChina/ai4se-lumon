"""Bind UI actions to the Playwright page owned by this run."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import struct
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Annotated, Literal

from playwright.async_api import Locator, Page
from playwright.async_api import TimeoutError as PlaywrightTimeout
from pydantic import Field, StrictInt, ValidationError

from lumon.auto_test.codex_runner import AutoTestTool
from lumon.auto_test.config import TargetSetup, http_origin
from lumon.auto_test.diagnostics import TestRedactor
from lumon.auto_test.model import Check, Record
from lumon.errors import PreflightError
from lumon.tools.safety import sanitize_output

MAX_PNG_BYTES = 8 * 1024 * 1024
_PASSWORD_INPUT = 'input[type="password"]'
Viewport = tuple[int, int]
Point = tuple[int, int]
_KEYS = {
    "ENTER": "Enter",
    "TAB": "Tab",
    "ESC": "Escape",
    "ESCAPE": "Escape",
    "BACKSPACE": "Backspace",
    "DELETE": "Delete",
    "SPACE": "Space",
    "ARROWUP": "ArrowUp",
    "ARROWDOWN": "ArrowDown",
    "ARROWLEFT": "ArrowLeft",
    "ARROWRIGHT": "ArrowRight",
    "UP": "ArrowUp",
    "DOWN": "ArrowDown",
    "LEFT": "ArrowLeft",
    "RIGHT": "ArrowRight",
}


class ScreenPoint(Record):
    x: StrictInt
    y: StrictInt


class PointerAction(ScreenPoint):
    type: Literal["click", "double_click", "move"]


class ScrollAction(ScreenPoint):
    type: Literal["scroll"]
    scroll_x: StrictInt
    scroll_y: StrictInt


class DragAction(Record):
    type: Literal["drag"]
    path: tuple[ScreenPoint, ...] = Field(min_length=2, max_length=32)


class TypeAction(Record):
    type: Literal["type"]
    text: str = Field(max_length=2000)


class KeyAction(Record):
    type: Literal["keypress"]
    keys: list[str] = Field(min_length=1, max_length=1)


class WaitAction(Record):
    type: Literal["wait"]


class ScreenshotAction(Record):
    type: Literal["screenshot"]


Selector = Annotated[str, Field(min_length=1, max_length=500)]


class LocatorClickAction(Record):
    type: Literal["click_locator"]
    selector: Selector


class LocatorFillAction(Record):
    type: Literal["fill_locator"]
    selector: Selector
    text: str = Field(max_length=2000)


class WaitForAction(Record):
    type: Literal["wait_for"]
    selector: Selector


LocatorAction = LocatorClickAction | LocatorFillAction | WaitForAction
UiAction = (
    PointerAction | ScrollAction | DragAction | TypeAction | KeyAction | WaitAction | LocatorAction
)


class ScreenRequest(Record):
    action: UiAction | ScreenshotAction


class Screen(ABC):
    def __init__(self) -> None:
        self.image_size: Viewport | None = None
        self.actions = 0

    async def perform(self, action: UiAction) -> None:
        await self.require_target()
        self.actions += 1
        if self.actions > 80:
            raise PreflightError("The Auto Test case exceeded the UI action limit.")
        await self.apply(action)

    async def screenshot(self) -> bytes:
        image = await self.capture_png()
        self.image_size = struct.unpack(">II", image[16:24])
        return image

    async def capture_png(self) -> bytes:
        await self.require_target()
        return validated_png(await self.capture())

    def point(self, x: int, y: int, viewport: Viewport) -> Point:
        width, height = self.image_size or viewport
        if min(width, height) <= 0 or not 0 <= x < width or not 0 <= y < height:
            raise PreflightError("Auto Test UI coordinates are outside the recorded screen.")
        return x * viewport[0] // width, y * viewport[1] // height

    async def setup(
        self, steps: tuple[TargetSetup, ...], *, credentials: Mapping[str, str] | None = None
    ) -> None:
        values = credentials or {}
        for step in steps:
            await self.require_target()
            value = values.get(step.environment_variable)
            if value is None and step.environment_variable:
                value = os.environ.get(step.environment_variable)
            if step.action == "fill" and not value:
                raise PreflightError("A configured QA account value is unavailable.")
            await self.setup_step(step, value or "")

    async def observe(self, check: Check) -> tuple[bool, bool, str]:
        await self.require_target()
        visible, text = await self._read_check(check)
        await self.require_target()
        actual = self.redact(text or ("visible" if visible else "not visible"))[:500]
        return _matches(check, visible, text), visible, actual

    async def _read_check(self, check: Check) -> tuple[bool, str]:
        return await self.element(
            check.selector,
            read_text=check.operator.startswith("text"),
            wait=check.operator != "not_visible",
        )

    @abstractmethod
    async def require_target(self) -> None: ...

    @abstractmethod
    async def capture(self) -> bytes: ...

    @abstractmethod
    async def apply(self, action: UiAction) -> None: ...

    @abstractmethod
    async def element(
        self, selector: str, *, read_text: bool, wait: bool = True
    ) -> tuple[bool, str]: ...

    @abstractmethod
    async def setup_step(self, step: TargetSetup, value: str) -> None: ...

    def redact(self, text: str) -> str:
        return sanitize_output(text)

    async def visible_controls(self) -> str:
        return ""


class _AmbiguousControl(PreflightError):
    """No action ran. The agent can refine its selector on the same screen."""


def browser_tool(
    screen: Screen, *, max_calls: int = 16, login_fields: Mapping[str, str] | None = None
) -> AutoTestTool:
    async def use_screen(arguments: object) -> dict[str, str]:
        try:
            request = ScreenRequest.model_validate(arguments)
        except ValidationError:
            raise PreflightError("Codex requested an invalid browser action.") from None
        action = request.action
        if isinstance(action, LocatorFillAction) and login_fields and action.text in login_fields:
            action = action.model_copy(update={"text": login_fields[action.text]})
        try:
            if action.type != "screenshot":
                await screen.perform(action)
        except _AmbiguousControl:
            return {"type": "inputText", "text": "Multiple matches. Choose a unique control."}
        except PlaywrightTimeout:
            await screen.require_target()
            return {
                "type": "inputText",
                "text": "Action timed out. Check the current state first. Never resubmit.",
            }
        image = await screen.screenshot()
        return {
            "type": "inputImage",
            "imageUrl": "data:image/png;base64," + base64.b64encode(image).decode(),
        }

    return AutoTestTool(
        name="test_screen",
        description=(
            "Prefer a unique role, label or ID. Use coordinates from the latest screen. "
            "For login, use fill_locator with exact local placeholders only in matching "
            "fields. Keep passwords masked. Check the result before acting again."
        ),
        input_schema=ScreenRequest.model_json_schema(),
        handle=use_screen,
        max_calls=max_calls,
        describe=screen.visible_controls,
    )


def validated_png(image: bytes) -> bytes:
    if not 24 <= len(image) <= MAX_PNG_BYTES or not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PreflightError("Auto Test could not obtain a valid PNG screenshot.")
    return image


def _matches(check: Check, visible: bool, text: str) -> bool:
    return {
        "visible": visible,
        "not_visible": not visible,
        "text_equals": visible and text == check.expected,
        "text_contains": visible and check.expected in text,
    }[check.operator]


def origin(url: str) -> str:
    try:
        endpoint = http_origin(re.sub(r"^ws(s?)://", r"http\1://", url, flags=re.I))
    except ValueError:
        return ""
    return endpoint.removesuffix(":443" if endpoint.startswith("https://") else ":80")


_INTERACTIVE = (
    "button, a[href], input:not([type=hidden]), select, textarea, summary, "
    "[role=button], [role=link], [role=tab], [role=checkbox], [contenteditable=true]"
)
_CONTROL_SUMMARY = r"""elements => {
    const controls = [];
    const short = text => (text || "").trim().replace(/\s+/g, " ").slice(0, 100);
    for (const node of elements.slice(0, 400)) {
        const rect = node.getBoundingClientRect();
        if (!rect.width || !rect.height || rect.bottom <= 0 || rect.right <= 0 ||
            rect.top >= innerHeight || rect.left >= innerWidth ||
            getComputedStyle(node).visibility !== "visible") continue;
        const tag = node.tagName.toLowerCase();
        const role = short(node.getAttribute("role")) || tag;
        const editable = node.matches("input, textarea, select, [contenteditable]");
        const label = short(node.getAttribute("aria-label")) || short(node.getAttribute("title")) ||
            (editable ? "" : short(node.textContent));
        const id = short(node.id);
        const testId = short(node.getAttribute("data-testid"));
        controls.push([role, label, id && "id=" + id, testId && "data-testid=" + testId]
            .filter(Boolean).join(" "));
        if (controls.length >= 24) break;
    }
    return controls.join("\n");
}"""


class WebScreen(Screen):
    def __init__(
        self,
        page: Page,
        *,
        redactor: TestRedactor | None = None,
        secret_selectors: tuple[str, ...] = (),
    ) -> None:
        super().__init__()
        self.page = page
        self._redactor = redactor or TestRedactor()
        self._secret_selectors = secret_selectors

    def redact(self, text: str) -> str:
        return self._redactor(text)

    async def require_target(self) -> None:
        if self.page.is_closed():
            raise PreflightError("The Auto Test browser page closed.")

    async def capture(self) -> bytes:
        mask = [self.page.locator(selector) for selector in self._secret_selectors]
        for frame in self.page.frames:
            mask.append(frame.locator(_PASSWORD_INPUT))
            mask.append(frame.locator('input[autocomplete$="password"]'))
            mask.extend(frame.get_by_text(value) for value in self._redactor.qa_values)
        return await self.page.screenshot(type="png", scale="css", timeout=10000, mask=mask)

    async def apply(self, action: UiAction) -> None:
        if isinstance(action, (LocatorClickAction, LocatorFillAction, WaitForAction)):
            await self._apply_locator(action)
            return
        viewport = self.page.viewport_size
        if viewport is None:
            raise PreflightError("Auto Test needs a fixed browser viewport.")
        bounds = (viewport["width"], viewport["height"])
        mouse = self.page.mouse
        if (
            action.type == "click"
            or action.type == "double_click"
            or action.type == "move"
            or action.type == "scroll"
        ):
            x, y = self.point(action.x, action.y, bounds)
            if action.type == "click":
                await mouse.click(x, y)
            elif action.type == "double_click":
                await mouse.dblclick(x, y)
            elif action.type == "move":
                await mouse.move(x, y)
            elif action.type == "scroll":
                await mouse.move(x, y)
                await mouse.wheel(action.scroll_x, action.scroll_y)
        elif action.type == "drag":
            points = [self.point(point.x, point.y, bounds) for point in action.path]
            await mouse.move(*points[0])
            await mouse.down()
            try:
                for point in points[1:]:
                    await mouse.move(*point)
            finally:
                await mouse.up()
        elif action.type == "type":
            await self._type(action.text)
        elif action.type == "keypress":
            await self.page.keyboard.press(_key(action.keys))
        else:
            await _wait()

    async def _apply_locator(self, action: LocatorAction) -> None:
        locator = self.page.locator(action.selector)
        if await locator.count() > 1:
            raise _AmbiguousControl("The Web action selector matches more than one element.")
        if action.type == "click_locator":
            await locator.click(timeout=5000)
        elif action.type == "fill_locator":
            if action.text in self._redactor.passwords:
                await self._fill_password(locator, action.text)
            else:
                await locator.fill(_typed_value(action.text), timeout=5000)
        else:
            await locator.wait_for(state="visible", timeout=5000)

    async def _type(self, text: str) -> None:
        if text not in self._redactor.passwords:
            await self.page.keyboard.insert_text(_typed_value(text))
            return
        for frame in self.page.frames:
            focused = frame.locator(f"{_PASSWORD_INPUT}:focus")
            if await focused.count() == 1:
                await self._fill_password(focused, text)
                return
        raise PreflightError("Focus a masked password field before entering a saved password.")

    async def _fill_password(self, locator: Locator, text: str) -> None:
        masked: object = await locator.evaluate(
            """field => {
                if (field.type !== "password") return false;
                field.style.setProperty("-webkit-text-security", "disc", "important");
                return true;
            }""",
            timeout=5000,
        )
        if masked is not True:
            raise PreflightError("Enter a saved password only in a masked password field.")
        await locator.fill(text, timeout=5000)

    async def visible_controls(self) -> str:
        await self.require_target()
        summary: object = await self.page.locator(_INTERACTIVE).evaluate_all(_CONTROL_SUMMARY)
        return self.redact(summary)[:3500] if isinstance(summary, str) else ""

    async def _read_check(self, check: Check) -> tuple[bool, str]:
        if not check.operator.startswith("text"):
            return await super()._read_check(check)
        last = (False, "")
        try:
            async with asyncio.timeout(2.5):
                while True:
                    await self.require_target()
                    last = await self.element(check.selector, read_text=True, wait=False)
                    if _matches(check, *last):
                        return last
                    await asyncio.sleep(0.1)
        except TimeoutError:
            return last

    async def element(
        self, selector: str, *, read_text: bool, wait: bool = True
    ) -> tuple[bool, str]:
        locator = self.page.locator(selector)
        if await locator.count() > 1:
            raise PreflightError("The Web assertion selector matches more than one element.")
        if wait:
            try:
                await locator.wait_for(state="visible", timeout=2500)
            except PlaywrightTimeout:
                return False, ""
        visible = await locator.is_visible()
        return visible, (
            await locator.inner_text(timeout=5000)
        ).strip() if visible and read_text else ""

    async def setup_step(self, step: TargetSetup, value: str) -> None:
        locator = self.page.locator(step.selector)
        if step.action == "fill":
            if value in self._redactor.passwords:
                await self._fill_password(locator, value)
            else:
                await locator.fill(value, timeout=15000)
        elif step.action == "click":
            await locator.click(timeout=15000)
        else:
            await locator.wait_for(state="visible", timeout=15000)


def _typed_value(text: str) -> str:
    if len(text) > 2000 or "\0" in text:
        raise PreflightError("The requested UI input exceeds the Auto Test text limit.")
    return text


def _key(keys: list[str]) -> str:
    if len(keys) != 1 or keys[0].upper() not in _KEYS:
        raise PreflightError("The requested key is unavailable in Auto Test.")
    return _KEYS[keys[0].upper()]


async def _wait() -> None:
    await asyncio.sleep(1)
