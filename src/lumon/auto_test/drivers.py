"""Bind UI actions to the test page or simulator app owned by this run."""

from __future__ import annotations

import asyncio
import os
import struct
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Literal
from urllib.parse import urlsplit

from playwright.async_api import Page
from pydantic import Field, StrictInt

from lumon.auto_test.config import TargetSetup
from lumon.auto_test.model import Check, Record
from lumon.errors import PreflightError
from lumon.tools.safety import sanitize_output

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


UiAction = PointerAction | ScrollAction | DragAction | TypeAction | KeyAction | WaitAction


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
        image = await self.capture()
        if not 24 <= len(image) <= 8 * 1024 * 1024 or not image.startswith(b"\x89PNG\r\n\x1a\n"):
            raise PreflightError("Auto Test could not obtain a valid PNG screenshot.")
        return image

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
        visible, text = await self.element(
            check.selector, read_text=check.operator.startswith("text")
        )
        actual = sanitize_output(text or ("visible" if visible else "not visible"))[:500]
        match = {
            "visible": visible,
            "not_visible": not visible,
            "text_equals": visible and text == check.expected,
            "text_contains": visible and check.expected in text,
        }[check.operator]
        return match, visible, actual

    @abstractmethod
    async def require_target(self) -> None: ...

    @abstractmethod
    async def capture(self) -> bytes: ...

    @abstractmethod
    async def apply(self, action: UiAction) -> None: ...

    @abstractmethod
    async def element(self, selector: str, *, read_text: bool) -> tuple[bool, str]: ...

    @abstractmethod
    async def setup_step(self, step: TargetSetup, value: str) -> None: ...


def origin(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https", "ws", "wss"} or parsed.username or parsed.password:
        return ""
    scheme = {"ws": "http", "wss": "https"}.get(parsed.scheme, parsed.scheme)
    return f"{scheme}://{parsed.netloc}"


class WebScreen(Screen):
    def __init__(self, page: Page, origins: frozenset[str]) -> None:
        super().__init__()
        self.page = page
        self.origins = origins
        self.network_error = ""

    async def require_target(self) -> None:
        if self.network_error:
            raise PreflightError(self.network_error)
        if origin(self.page.url) not in self.origins:
            raise PreflightError("The browser left the configured QA origins.")

    async def capture(self) -> bytes:
        return await self.page.screenshot(type="png", scale="css", timeout=10000)

    async def apply(self, action: UiAction) -> None:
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
            await self.page.keyboard.insert_text(_typed_value(action.text))
        elif action.type == "keypress":
            await self.page.keyboard.press(_key(action.keys))
        else:
            await _wait()

    async def element(self, selector: str, *, read_text: bool) -> tuple[bool, str]:
        locator = self.page.locator(selector)
        if await locator.count() > 1:
            raise PreflightError("The Web assertion selector matches more than one element.")
        visible = await locator.is_visible()
        return visible, (
            await locator.inner_text(timeout=5000)
        ).strip() if visible and read_text else ""

    async def setup_step(self, step: TargetSetup, value: str) -> None:
        locator = self.page.locator(step.selector)
        if step.action == "fill":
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
