"""Start the local Playwright browser with a limited process environment."""

import plistlib
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from xml.parsers.expat import ExpatError

from playwright.async_api import Browser, async_playwright
from playwright.async_api import Error as PlaywrightError

from lumon.auto_test.diagnostics import Redact, TestRedactor, diagnostic_detail
from lumon.auto_test.process import build_environment
from lumon.errors import PreflightError


@dataclass(frozen=True, slots=True)
class ChromiumHost:
    value: str
    app_path: str = ""

    @property
    def target(self) -> str:
        return self.app_path or self.value

    @property
    def names(self) -> tuple[str, ...]:
        # Accept the exact .app bundle when multiple Playwright/Puppeteer builds share
        # the bundle ID; never accept a generic display name shared with another browser.
        return (self.app_path,) if self.app_path else (self.value,)


def chromium_host(browser: Browser) -> ChromiumHost:
    # The headed browser uses Playwright's bundled executable, with no channel override.
    executable = Path(browser.browser_type.executable_path)
    contents = executable.parent.parent
    if (
        not executable.is_absolute()
        or executable.parent.name != "MacOS"
        or contents.name != "Contents"
        or contents.parent.suffix != ".app"
    ):
        raise PreflightError("Computer Use requires a local macOS Chromium application.")
    try:
        info: object = plistlib.loads((contents / "Info.plist").read_bytes())
    except (OSError, ValueError, ExpatError, plistlib.InvalidFileException) as exc:
        raise PreflightError("Cannot read the Chromium application bundle.") from exc
    bundle = (
        cast(dict[str, object], info).get("CFBundleIdentifier") if isinstance(info, dict) else None
    )
    if not isinstance(bundle, str) or not re.fullmatch(
        r"[A-Za-z0-9-]+(?:[.][A-Za-z0-9-]+)+", bundle
    ):
        raise PreflightError("Invalid Chromium bundle identifier.")
    return ChromiumHost(bundle, str(contents.parent))


@asynccontextmanager
async def local_chromium(*, redact: Redact | None = None) -> AsyncGenerator[Browser]:
    async with async_playwright() as playwright:
        environment: dict[str, str | float | bool] = {**build_environment()}
        try:
            browser = await playwright.chromium.launch(
                headless=False, env=environment, timeout=15000
            )
        except PlaywrightError as exc:
            detail = diagnostic_detail("Start local Chromium", exc, redact or TestRedactor())
            raise PreflightError(detail) from exc
        async with browser:
            yield browser
