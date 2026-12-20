"""Keep native Computer Use on the recorded Playwright page and enter text locally."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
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
from lumon.auto_test.config import TargetSetup
from lumon.auto_test.diagnostics import RunLog, TestRedactor
from lumon.auto_test.drivers import SetupTarget, origin, validated_png
from lumon.auto_test.isolation import ChromiumHost
from lumon.auto_test.model import Record
from lumon.auto_test.platforms import PlatformLogin
from lumon.errors import PreflightError


class _WebText(Record):
    text: str = Field(min_length=1, max_length=2000, repr=False)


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
    on_username: Callable[[str], None] | None = None
    mock_entry: str = ""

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
            if not password and self.on_username:
                self.on_username(value)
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
            await self.require_target()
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

    def _entry_tool(self, recovery: ComputerUseRecovery) -> AutoTestTool:
        async def navigate(arguments: object) -> dict[str, str]:
            await self.require_target()
            if arguments != {} or not self.mock_entry or origin(self.page.url) != self.endpoint:
                raise PreflightError("Open the mock record only from the selected QA app.")
            recovery.needs_screen = True
            try:
                await self.page.goto(
                    self.endpoint + self.mock_entry, wait_until="domcontentloaded", timeout=25000
                )
            except PlaywrightError:
                raise PreflightError("Could not open the mock detail page.") from None
            return {"type": "inputText", "text": "Inspect the detail screen. Verify the record."}

        return AutoTestTool(
            "open_mock_record",
            "After login, open the configured mock detail page once.",
            Record.model_json_schema(),
            navigate,
            1,
        )

    def _text_tool(
        self, login: PlatformLogin | None, recovery: ComputerUseRecovery
    ) -> AutoTestTool:
        restricted: tuple[str, ...] = ()
        if login:
            credentials = login.placeholders()
            restricted = (*credentials, *credentials.values(), *login.credentials.values())

        async def insert(arguments: object) -> dict[str, str]:
            try:
                text = _WebText.model_validate(arguments).text
            except ValidationError:
                raise PreflightError("Invalid Web text input.") from None
            if self.redactor(text) != text or any(item and item in text for item in restricted):
                raise PreflightError("Use only non-credential Web text.")
            recovery.needs_screen = True
            await self._insert_text(text)
            return {"type": "inputText", "text": "Check the field with get_app_state."}

        return AutoTestTool(
            "insert_web_text",
            "Insert non-credential text at the cursor in the focused editable field.",
            _WebText.model_json_schema(),
            insert,
            32,
        )

    async def _insert_text(self, text: str) -> None:
        await self.require_target()
        # set_content on a fresh about:blank page has an opaque origin. Never treat
        # an empty endpoint as permission to write on an arbitrary site.
        if self.endpoint:
            if origin(self.page.url) != self.endpoint:
                raise PreflightError("Enter text only on the configured QA origin.")
        elif self.page.url != "about:blank":
            raise PreflightError("No configured QA origin for Web text.")
        try:
            # Check focus and insert in the same task. A second keyboard call could
            # send text to a different field after navigation or a focus change.
            async with asyncio.timeout(5):
                inserted: object = await self.page.evaluate(
                    """({origin, text}) => {
                        if (location.origin !== origin ||
                            (origin === 'null' && location.href !== 'about:blank')) return false;
                        const field = document.activeElement;
                        if (!field?.matches(':focus') ||
                            field.closest('[data-lumon-login], [autocomplete$="password" i]'))
                            return false;
                        if (field instanceof HTMLInputElement) {
                            if (!['text', 'search', 'email', 'tel', 'url'].includes(field.type))
                                return false;
                        } else if (!(field instanceof HTMLTextAreaElement)) {
                            const selection = document.getSelection();
                            if (!field.isContentEditable || !selection ||
                                !field.contains(selection.anchorNode) ||
                                !field.contains(selection.focusNode)) return false;
                        }
                        if (field.disabled || field.readOnly) return false;
                        return document.execCommand('insertText', false, text);
                    }""",
                    {"origin": self.endpoint or "null", "text": text},
                )
        except (PlaywrightError, TimeoutError):
            raise PreflightError("Could not enter Web text.") from None
        if inserted is not True:
            raise PreflightError("Click an editable non-password field on the QA page.")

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
            session.local_tools = (self._text_tool(login, recovery),)
            if self.mock_entry:
                session.local_tools += (self._entry_tool(recovery),)
                instructions += " After login call open_mock_record, then inspect the new screen."
            reply = await session.turn(
                prompt,
                self._login_tool(login, recovery),
                schema,
                instructions=(
                    f"Use Computer Use with app={json.dumps(self.host.target)} on the current QA "
                    "page only. Start with get_app_state. Stay in this tab. Never use browser "
                    "chrome, DevTools or reveal credentials. Judge only visible evidence. "
                    "For Chinese or other non-ASCII text, click the field, use insert_web_text, "
                    "then verify with get_app_state. Never use it for credentials. " + instructions
                ),
                timeout=timeout,
            )
            if recovery.check_target:
                await recovery.check_target()
            confirmed = (
                not recovery.needs_screen and COMPUTER_USE_SERVER in session.successful_mcp_servers
            )
            return WebReply(reply, confirmed, recovery.uncertain_action)
