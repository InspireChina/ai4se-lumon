"""Find or create a test record through a configured QA business portal."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from urllib.parse import urlsplit

from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Locator, Page, Request, Route
from pydantic import ValidationError

from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import Identifier, TestEnvironment
from lumon.auto_test.diagnostics import redact_diagnostic
from lumon.auto_test.drivers import WebScreen, browser_tool, origin
from lumon.auto_test.fixtures import CleanupError
from lumon.auto_test.model import PortalData, Record
from lumon.auto_test.runtime import TestRuntime
from lumon.errors import PreflightError

_RULES = """Use test_screen only on this QA platform. Check role, eligibility, state and time.
Find mode is read-only. For observational cases verify access through the configured
QA account's business relationships. For writes require dedicated, owned test data.
In create mode add one reversible synthetic row with the exact tag
only if row removal exists. Look up the tag after an uncertain write. Never resubmit,
notify, publish, edit or delete. Leave the tagged row visible. Return only a standalone
visible reference from that row (or the found record), or null if uncertain."""
_REMOVE = re.compile(r"^(?:delete|remove|刪除|删除|移除)$", re.I)


class _PortalResult(Record):
    reference: Identifier | None


# Playwright caches the wrapped route callback on its bound instance.
@dataclass
class _PortalAccess:
    endpoint: str
    tag: str | None
    submitted: Request | None = None
    removing: str | None = None
    removal: Request | None = None

    async def intercept(self, route: Route) -> None:
        request = route.request
        local = origin(request.url) == self.endpoint
        if request.method in {"GET", "HEAD", "OPTIONS"}:
            if local or request.resource_type in {"image", "font", "stylesheet", "script"}:
                await route.continue_()
                return
        elif local:
            path = urlsplit(request.url).path.rstrip("/").lower()
            if self._removes_owned_record(request):
                self.removal = request
                await route.continue_()
                return
            if request.method == "POST" and path.endswith(("/login", "/signin", "/sign-in")):
                await route.continue_()
                return
            body = request.post_data_buffer or b""
            if (
                request.method == "POST"
                and self.tag
                and not self.submitted
                and self.tag.encode() in body
            ):
                self.submitted = request
                await route.continue_()
                return
        await route.abort()

    def _removes_owned_record(self, request: Request) -> bool:
        if not self.removing or self.removal or request.method not in {"DELETE", "POST"}:
            return False
        path = urlsplit(request.url).path.split("/")
        body = request.post_data_buffer or b""
        return self.removing in path or bool(self.tag and self.tag.encode() in body)


def _owned_row(page: Page, tag: str) -> Locator:
    return page.locator('tr, [role="row"], li').filter(has=page.get_by_text(tag, exact=True))


async def _cleanup(page: Page, access: _PortalAccess, tag: str) -> None:
    try:
        async with asyncio.timeout(12):
            row = _owned_row(page, tag)
            if origin(page.url) != access.endpoint or await row.count() != 1:
                raise CleanupError(f"Check portal cleanup for {tag}.")
            # Only the row with our unpredictable tag can initiate the removal.
            access.removing = access.removing or tag
            await row.get_by_role("button", name=_REMOVE).click(timeout=4000)
            await row.wait_for(state="detached", timeout=5000)
            response = await access.removal.response() if access.removal else None
            if not response or not response.ok:
                raise CleanupError(f"Check portal cleanup for {tag}.")
    except (PlaywrightError, TimeoutError) as exc:
        raise CleanupError(f"Check portal cleanup for {tag}.") from exc


async def _verify_reference(page: Page, access: _PortalAccess, reply: str) -> str:
    try:
        reference = _PortalResult.model_validate_json(reply).reference
    except ValidationError:
        raise PreflightError("Invalid QA portal reference.") from None
    if not reference or origin(page.url) != access.endpoint:
        raise PreflightError("No verified QA record on the business portal.")
    scope = _owned_row(page, access.tag) if access.tag else page
    if not await scope.get_by_text(reference, exact=True).is_visible():
        raise PreflightError("The portal reference was not visible.")
    if access.tag:
        response = await access.submitted.response() if access.submitted else None
        if not response or not response.ok:
            raise PreflightError("The QA platform did not confirm creation.")
    return reference


@asynccontextmanager
async def portal_reference(
    runtime: TestRuntime,
    codex: CodexTestRunner,
    option: PortalData,
    kind: TestEnvironment,
    requirement: str,
    tag: str,
    *,
    read_only_ui: bool,
) -> AsyncGenerator[str]:
    create = option.mode == "create"
    build, login = await runtime.data_portal(option.target, kind, option.account, create=create)
    account = next((item for key, item in login.accounts if key == option.account), None)
    fields: dict[str, str] = {}
    if account:
        fields["{{username}}"] = account.username
        if account.password:
            fields["{{password}}"] = account.password.get_secret_value()
    access = _PortalAccess(origin(build.start_url), tag if create else None)
    context = await build.browser.new_context(accept_downloads=False, service_workers="block")
    try:
        await context.route("**/*", access.intercept)
        page = await context.new_page()
        screen = WebScreen(page, redactor=runtime.redactor)
        await page.goto(build.start_url, wait_until="domcontentloaded", timeout=20000)
        await screen.setup(login.setup, credentials=login.credentials)
        prompt = json.dumps(
            {
                "mode": option.mode,
                "read_only_ui": read_only_ui,
                "tag": access.tag,
                "requirement": requirement,
                "hints": redact_diagnostic(option.instruction, runtime.redactor),
                "login_placeholders": list(fields),
                "controls": await screen.visible_controls(),
            },
            ensure_ascii=False,
        )
        reference: str | None = None
        try:
            reply = await codex.turn(
                prompt,
                browser_tool(screen, max_calls=48, login_fields=fields),
                _PortalResult.model_json_schema(),
                instructions=_RULES,
                timeout=180,
                screenshot=await screen.screenshot(),
            )
            reference = await _verify_reference(page, access, reply)
            yield reference
        finally:
            if access.submitted:
                access.removing = reference
                await _cleanup(page, access, tag)
    finally:
        await context.close()
