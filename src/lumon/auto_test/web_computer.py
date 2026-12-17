"""Keep native Computer Use on the recorded Playwright page and fill credentials locally."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page
from pydantic import ValidationError

from lumon.auto_test.codex_runner import (
    COMPUTER_USE_SERVER,
    AutoTestTool,
    CodexTestRunner,
    ComputerUseRecovery,
)
from lumon.auto_test.config import TargetSetup
from lumon.auto_test.diagnostics import RunLog, TestRedactor
from lumon.auto_test.drivers import SetupTarget, origin, validated_png
from lumon.auto_test.isolation import ChromiumHost
from lumon.auto_test.model import Record
from lumon.auto_test.platforms import PlatformLogin
from lumon.errors import PreflightError


class _FocusSession(Protocol):
    # Playwright leaves CDP payloads untyped. Only the focus override is needed here.
    async def send(self, method: str, params: dict[str, bool]) -> object: ...


async def _disable_focus_emulation(session: _FocusSession) -> None:
    await session.send("Emulation.setFocusEmulationEnabled", {"enabled": False})


class _LoginField(Record):
    field: Literal["username", "password"]


@dataclass(frozen=True, slots=True)
class WebReply:
    text: str
    confirmed: bool
    uncertain_action: bool


@dataclass(frozen=True, slots=True)
class WebWindow(SetupTarget):
    page: Page
    host: ChromiumHost
    endpoint: str
    redactor: TestRedactor
    secret_selectors: tuple[str, ...] = ()

    async def require_target(self) -> None:
        if self.page.is_closed():
            raise PreflightError("The Auto Test browser page closed.")

    async def focused(self) -> bool:
        await self.require_target()
        try:
            async with asyncio.timeout(5):
                return (
                    await self.page.evaluate(
                        "document.visibilityState === 'visible' && document.hasFocus()"
                    )
                    is True
                )
        except (PlaywrightError, TimeoutError):
            # Navigation can destroy the execution context while checking focus.
            return False

    async def focus(self) -> None:
        await self.require_target()
        try:
            async with asyncio.timeout(10):
                await self.page.bring_to_front()
                while not await self.focused():
                    await asyncio.sleep(0.1)
        except (PlaywrightError, TimeoutError) as exc:
            raise PreflightError("Cannot focus the original Chromium test page.") from exc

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

    async def setup_step(self, step: TargetSetup, value: str) -> None:
        locator = self.page.locator(step.selector)
        if step.action == "fill":
            password = value in self.redactor.passwords or "PASSWORD" in step.environment_variable
            await self._fill(locator, value, password=password)
        elif step.action == "click":
            await locator.click(timeout=15000)
        else:
            await locator.wait_for(state="visible", timeout=15000)

    async def _fill(self, locator: Locator, value: str, *, password: bool) -> None:
        if not self.endpoint or origin(self.page.url) != self.endpoint:
            raise PreflightError("Enter credentials only on the configured QA origin.")
        # Pin the validated element so a focus change cannot redirect a saved password.
        try:
            element = await locator.element_handle(timeout=15000)
            safe: object = await element.evaluate(
                """(field, options) => {
                    if (field.ownerDocument.location.origin !== options.origin ||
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
        account = next((item for key, item in login.accounts if key == login.reference), None)
        if account is None:
            return None

        async def fill(arguments: object) -> dict[str, str]:
            try:
                request = _LoginField.model_validate(arguments)
            except ValidationError:
                raise PreflightError("Invalid Web login field.") from None
            recovery.needs_screen = True
            if not await self.focused():
                await self.focus()
                return {"type": "inputText", "text": "Focus restored. Inspect the page again."}
            password = request.field == "password"
            value = account.username
            if password:
                if not account.password:
                    raise PreflightError("The selected Web account has no saved password.")
                value = account.password.get_secret_value()
            await self._fill(self.page.locator("input:focus"), value, password=password)
            return {"type": "inputText", "text": "Filled locally. Inspect the page again."}

        return AutoTestTool(
            "fill_web_login",
            "Focus the login input. Fill the selected account locally. Never reveal it.",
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
        await self.require_target()
        # Playwright enables focus emulation by default, even for background tabs.
        cdp = await self.page.context.new_cdp_session(self.page)
        await _disable_focus_emulation(cdp)
        await self.focus()
        recovery = ComputerUseRecovery(self.focus, log, needs_screen=True, focused=self.focused)
        async with codex.session(computer_use=self.host, workspace=workspace) as session:
            session.recovery = recovery
            reply = await session.turn(
                prompt,
                self._login_tool(login, recovery),
                schema,
                instructions=(
                    f"Use Computer Use with app={json.dumps(self.host.target)} on the current QA "
                    "page only. Start with get_app_state. Stay in this tab. Never use browser "
                    "chrome, DevTools or reveal credentials. Judge only visible evidence. "
                    + instructions
                ),
                timeout=timeout,
            )
            confirmed = (
                not recovery.needs_screen
                and COMPUTER_USE_SERVER in session.successful_mcp_servers
                and await self.focused()
            )
            return WebReply(reply, confirmed, recovery.uncertain_action)
