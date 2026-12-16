"""Shared setup and mobile evidence helpers."""

from __future__ import annotations

import os
import re
import struct
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Literal

from pydantic import Field, StrictInt

from lumon.auto_test.config import TargetSetup, http_origin
from lumon.auto_test.model import Record
from lumon.errors import PreflightError

MAX_PNG_BYTES = 8 * 1024 * 1024
Viewport = tuple[int, int]
Point = tuple[int, int]


class ScreenPoint(Record):
    x: StrictInt
    y: StrictInt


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


class SetupTarget(ABC):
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

    @abstractmethod
    async def require_target(self) -> None: ...

    @abstractmethod
    async def setup_step(self, step: TargetSetup, value: str) -> None: ...


class Screen(SetupTarget):
    def __init__(self) -> None:
        self.image_size: Viewport | None = None
        self.actions = 0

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

    @abstractmethod
    async def capture(self) -> bytes: ...


def validated_png(image: bytes) -> bytes:
    if not 24 <= len(image) <= MAX_PNG_BYTES or not image.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PreflightError("Auto Test could not obtain a valid PNG screenshot.")
    return image


def origin(url: str) -> str:
    try:
        endpoint = http_origin(re.sub(r"^ws(s?)://", r"http\1://", url, flags=re.I))
    except ValueError:
        return ""
    return endpoint.removesuffix(":443" if endpoint.startswith("https://") else ":80")
