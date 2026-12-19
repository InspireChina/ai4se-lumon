"""Supply synthetic JSON to one browser context, never to a shared QA service."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Request, Route
from playwright.async_api import Error as PlaywrightError
from pydantic import TypeAdapter

from lumon.auto_test.diagnostics import Redact
from lumon.auto_test.drivers import origin
from lumon.auto_test.model import MockData
from lumon.auto_test.sources import Sources
from lumon.errors import PreflightError

_SENSITIVE = re.compile(
    r"(?i)(?:^|[/_.-])(?:auth|login|sign-?in|logout|password|permissions?|oauth|sessions?|tokens?)"
    r"(?:$|[/_.-])"
)


_FIELDS = TypeAdapter(dict[str, str])
_LOGIN = re.compile(
    r"/(?:[A-Za-z0-9_-]+/)*(?:login|sign-in|signin|auth/(?:[A-Za-z0-9_-]+/)?fake)/?"
)


def _login_request(request: Request, endpoint: str, username: str) -> bool:
    url = urlsplit(request.url)
    if (
        request.method != "POST"
        or request.resource_type not in {"fetch", "xhr"}
        or not endpoint
        or origin(request.url) != endpoint
        or url.username is not None
        or url.query
        or not _LOGIN.fullmatch(url.path)
    ):
        return False
    try:
        fields = _FIELDS.validate_python(request.post_data_json, strict=True)
    except (PlaywrightError, TypeError, ValueError):
        return False
    # Accept only a flat account identifier and optional password. No business payloads.
    fields.pop("password", None)
    return list(fields.values()) == [username]


@dataclass(slots=True)
class WebMock:
    target: str | None
    path: str
    status: int
    body: str = field(repr=False)
    used: bool = False

    login_blocked: bool = field(default=False, init=False)
    _filled: str = field(default="", repr=False, init=False)
    _submitted: bool = field(default=False, init=False)

    def arm_login(self, username: str) -> None:
        self._filled = username

    async def install(
        self, context: BrowserContext, start_url: str, *, login_username: str | None = None
    ) -> None:
        endpoint = origin(start_url)

        async def intercept(route: Route) -> None:
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                if (
                    not self.used
                    and not self._submitted
                    and login_username
                    and self._filled == login_username
                    and _login_request(request, endpoint, login_username)
                ):
                    # Reserve this one login before yielding. Never replay a POST on redirect.
                    self._submitted = True
                    try:
                        response = await route.fetch(max_redirects=0, timeout=15000)
                    except PlaywrightError:
                        self.login_blocked = True
                        await route.abort()
                        return
                    if 200 <= response.status < 300:
                        await route.fulfill(response=response)
                        return
                    self.login_blocked = True
                elif _SENSITIVE.search(urlsplit(request.url).path):
                    self.login_blocked = True
                await route.abort()
                return
            if (
                request.method == "GET"
                and request.resource_type in {"fetch", "xhr"}
                and origin(request.url) == endpoint
                and urlsplit(request.url).path == self.path
            ):
                self.used = True
                await route.fulfill(
                    status=self.status, content_type="application/json", body=self.body
                )
                return
            await route.continue_()

        await context.route("**/*", intercept)


async def web_mock(option: MockData, sources: Sources, redact: Redact) -> WebMock:
    path = option.path.replace("{{fixture}}", option.reference)
    if (
        not re.fullmatch(r"/[A-Za-z0-9_][A-Za-z0-9_./-]*", path)
        or "//" in path
        or any(part in {".", ".."} for part in path.split("/"))
        or _SENSITIVE.search(path)
        or 300 <= option.status < 400
    ):
        raise PreflightError("Use an exact, non-authentication QA API path and JSON response.")
    body = option.body
    if option.repository or option.fixture_file:
        file = PurePosixPath(option.fixture_file or "")
        if (
            body
            or not option.repository
            or file.suffix != ".json"
            or not {"fixtures", "mocks", "__fixtures__", "__mocks__"}.intersection(file.parts)
        ):
            raise PreflightError("Select one checked-in JSON fixture or inline synthetic JSON.")
        body = await sources.context(option.repository, "read", str(file))
    body = body.replace("{{fixture}}", option.reference)
    try:
        # Canonicalize escaped keys before redaction and reject non-finite JSON numbers.
        response = json.dumps(json.loads(body), ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError):
        raise PreflightError("The mock API response is not valid JSON.") from None
    if redact(response) != response or "[REDACTED]" in response:
        raise PreflightError("The mock API response contains restricted values.")
    return WebMock(option.target, path, option.status, response)
