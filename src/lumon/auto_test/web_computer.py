"""Keep native Computer Use on the recorded Playwright page and protect QA credentials."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from pydantic import Field, ValidationError

from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestRunner,
    ComputerUseRecovery,
)
from lumon.auto_test.diagnostics import RunLog, TestRedactor
from lumon.auto_test.drivers import origin, setup_value, validated_png
from lumon.auto_test.isolation import ChromiumHost
from lumon.auto_test.model import Record
from lumon.auto_test.platforms import PlatformLogin
from lumon.auto_test.prompts import render_prompt
from lumon.errors import PreflightError


class _LoginField(Record):
    field: Literal["username", "password", "setup"]
    step: int | None = Field(default=None, strict=True, ge=1)


@dataclass(frozen=True, slots=True)
class WebReply:
    text: str
    confirmed: bool
    uncertain_action: bool


@dataclass(frozen=True, slots=True)
class WebWindow:
    page: Page
    host: ChromiumHost
    endpoint: str
    redactor: TestRedactor
    secret_selectors: tuple[str, ...] = ()

    async def require_target(self) -> None:
        if self.page.is_closed():
            raise PreflightError("The Auto Test browser page closed.")

    def _other_pages(self) -> set[Page]:
        browser = self.page.context.browser
        contexts = browser.contexts if browser else [self.page.context]
        return {
            page
            for context in contexts
            for page in context.pages
            if page is not self.page and not page.is_closed()
        }

    async def _select_target(self, log: RunLog | None) -> ComputerUseRecovery:
        await self.require_target()
        others = self._other_pages()
        if others:
            # Native actions address the app. Select the recorded page once per target turn.
            try:
                async with asyncio.timeout(10):
                    await self.page.bring_to_front()
            except (PlaywrightError, TimeoutError) as exc:
                raise PreflightError("Cannot select the Chromium test page.") from exc

        async def check_target() -> None:
            await self.require_target()
            if self._other_pages() - others:
                raise PreflightError("Another Chromium page opened during the Web test.")

        return ComputerUseRecovery(
            self.require_target, log, needs_screen=True, check_target=check_target
        )

    async def capture_png(self) -> bytes:
        await self.require_target()
        mask = [self.page.locator(selector) for selector in self.secret_selectors]
        for frame in self.page.frames:
            mask.append(
                frame.locator(
                    'input[type="password"], input[autocomplete$="password"], [data-lumon-login]'
                )
            )
            mask.extend(frame.get_by_text(value) for value in self.redactor.qa_values)
        image = await self.page.screenshot(type="png", scale="css", timeout=10000, mask=mask)
        return validated_png(image)

    async def _fill(self, locator: Locator, value: str, *, password: bool) -> None:
        if not self.endpoint or origin(self.page.url) != self.endpoint:
            raise PreflightError("Enter credentials only on the configured QA origin.")
        # Pin the validated element so a focus change cannot redirect a saved password.
        try:
            element = await locator.element_handle(timeout=15000)
            safe: object = await element.evaluate(
                """(field, options) => {
                    if (field.ownerDocument.location.origin !== options.origin ||
                        field.ownerDocument.activeElement !== field ||
                        !(field instanceof HTMLInputElement) ||
                        (options.password && field.type !== 'password')) return false;
                    field.setAttribute('data-lumon-login', '');
                    field.style.setProperty('-webkit-text-security', 'disc', 'important');
                    return true;
                }""",
                {"origin": self.endpoint, "password": password},
            )
            if safe is not True:
                raise PreflightError("Use the matching login input and a masked password field.")
            await element.fill(value, timeout=15000)
        except PlaywrightError as exc:
            raise PreflightError("Could not fill the QA login field.") from exc

    def _login_tool(
        self, login: PlatformLogin | None, recovery: ComputerUseRecovery
    ) -> AutoTestTool | None:
        if not login:
            return None
        if not login.reference and not any(step.action == "fill" for step in login.setup):
            return None

        async def fill(arguments: object) -> dict[str, str]:
            try:
                request = _LoginField.model_validate(arguments)
            except ValidationError:
                raise PreflightError("Invalid Web login field.") from None
            recovery.needs_screen = True
            await self.require_target()
            if request.field == "setup":
                step, value = setup_value(login, request.step)
                password = (
                    value in self.redactor.passwords or "PASSWORD" in step.environment_variable
                )
                locator = self.page.locator(step.selector)
            else:
                if request.step is not None:
                    raise PreflightError("Use step only for configured login fields.")
                password = request.field == "password"
                value = login.account_value(login.reference, password=password)
                locator = self.page.locator("input:focus")
            await self._fill(locator, value, password=password)
            return {"type": "inputText", "text": render_prompt("tools.web_filled")}

        return AutoTestTool(
            "fill_web_login",
            render_prompt("tools.fill_web_login"),
            _LoginField.model_json_schema(),
            fill,
            None,
        )

    async def explore(
        self,
        codex: CodexTestRunner,
        workspace: Path,
        *,
        login: PlatformLogin | None,
        log: RunLog | None,
        prompt: str,
        schema: dict[str, object],
        instructions: str,
        timeout: float | None = None,
    ) -> WebReply:
        recovery = await self._select_target(log)
        async with codex.session(computer_use=self.host, workspace=workspace) as session:
            session.recovery = recovery
            reply = await session.turn(
                prompt,
                self._login_tool(login, recovery),
                schema,
                instructions=render_prompt(
                    "ui.web", app=json.dumps(self.host.target), scenario=instructions
                ),
                timeout=timeout,
            )
            if recovery.check_target:
                await recovery.check_target()
            confirmed = (
                not recovery.needs_screen and COMPUTER_USE_SERVER in session.successful_mcp_servers
            )
            return WebReply(reply, confirmed, recovery.uncertain_action)
