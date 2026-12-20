"""Shared setup and mobile evidence helpers."""

from __future__ import annotations

import os
import re

from lumon.auto_test.config import TargetSetup, http_origin
from lumon.auto_test.platforms import PlatformLogin
from lumon.errors import PreflightError

MAX_PNG_BYTES = 8 * 1024 * 1024


def setup_value(login: PlatformLogin, index: int | None) -> tuple[TargetSetup, str]:
    """Resolve only a configured fill, never a variable name from the model."""
    if index is None or index < 1 or index > len(login.setup):
        raise PreflightError("Select a configured setup field.")
    step = login.setup[index - 1]
    if step.action != "fill" or not step.environment_variable:
        raise PreflightError("Select a configured setup field.")
    value = login.credentials.get(step.environment_variable)
    if value is None:
        value = os.environ.get(step.environment_variable)
    if not value:
        raise PreflightError("A configured QA account value is unavailable.")
    return step, value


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
