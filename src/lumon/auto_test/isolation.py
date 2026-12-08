"""Start the local Playwright browser with a limited process environment."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from playwright.async_api import Browser, async_playwright
from playwright.async_api import Error as PlaywrightError

from lumon.auto_test.diagnostics import Redact, TestRedactor, diagnostic_detail
from lumon.auto_test.process import build_environment
from lumon.errors import PreflightError


@asynccontextmanager
async def local_chromium(*, redact: Redact | None = None) -> AsyncGenerator[Browser]:
    async with async_playwright() as playwright:
        environment: dict[str, str | float | bool] = {**build_environment()}
        try:
            browser = await playwright.chromium.launch(
                headless=True, env=environment, timeout=15000
            )
        except PlaywrightError as exc:
            detail = diagnostic_detail("Start local Chromium", exc, redact or TestRedactor())
            raise PreflightError(detail) from exc
        async with browser:
            yield browser
