"""Supply synthetic JSON to one browser context, never to a shared QA service."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Request, Response, Route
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


@dataclass(frozen=True, slots=True)
class LoginRoute:
    url: str
    fields: tuple[str, ...]


def _login_request(request: Request, username: str) -> LoginRoute | None:
    url = urlsplit(request.url)
    if (
        request.method != "POST"
        or request.resource_type not in {"fetch", "xhr"}
        or not origin(request.url)
        or url.username is not None
        or url.query
        or url.fragment
        or not _LOGIN.fullmatch(url.path)
    ):
        return None
    try:
        fields = _FIELDS.validate_python(request.post_data_json, strict=True)
    except (PlaywrightError, TypeError, ValueError):
        return None
    # Accept only a flat account identifier and optional password. No business payloads.
    keys = tuple(sorted(fields))
    fields.pop("password", None)
    if list(fields.values()) != [username]:
        return None
    return LoginRoute(request.url, keys)


@dataclass(slots=True)
class LoginRoutes:
    """One build in one run. Never retain credentials, headers or browser state."""

    _routes: dict[str, set[LoginRoute]] = field(
        default_factory=dict[str, set[LoginRoute]], repr=False
    )

    def observe(self, site: str, reference: str, username: str) -> LoginObserver:
        return LoginObserver(origin(site), username, self._routes.setdefault(reference, set()))

    def lookup(self, reference: str) -> LoginRoute | None:
        routes = self._routes.get(reference)
        return next(iter(routes)) if routes and len(routes) == 1 else None


@dataclass(repr=False)
class LoginObserver:
    site: str
    username: str
    routes: set[LoginRoute]
    armed: bool = False

    def arm_login(self, username: str) -> None:
        self.armed = username == self.username

    def response(self, response: Response) -> None:
        # Only a direct successful login from the real application can establish a route.
        if not self.armed or not 200 <= response.status < 300 or response.from_service_worker:
            return
        request = response.request
        if (
            request.method != "POST"
            or not request.url.startswith("https://")
            or re.search(r"(?i)[./_-](?:prod(?:uction)?|live|prd)(?:[./:_-]|$)", request.url)
            or request.redirected_from
            or request.service_worker is not None
            or origin(request.frame.url) != self.site
            or request.headers.get("origin", self.site) != self.site
        ):
            return
        login = _login_request(request, self.username)
        if login and len(self.routes) < 2:
            self.routes.add(login)


@dataclass(slots=True)
class WebMock:
    target: str | None
    path: str
    status: int
    body: str = field(repr=False)
    used: bool = False
    entry: str = ""

    login_error: str = field(default="", init=False)
    _filled: str = field(default="", repr=False, init=False)
    _submitted: bool = field(default=False, init=False)
    _authenticated: str = field(default="", init=False)

    def arm_login(self, username: str) -> None:
        self._filled = username

    async def _login(
        self, route: Route, site: str, username: str | None, confirmed: LoginRoute | None
    ) -> None:
        request = route.request
        if not _SENSITIVE.search(urlsplit(request.url).path):
            await route.abort()
            return
        if self.used or self._submitted or not username or self._filled != username:
            self.login_error = "Use the selected QA account for a single login before the mock."
            await route.abort()
            return
        login = _login_request(request, username)
        destination = origin(request.url)
        if not login:
            self.login_error = "Check the login path and the selected account fields."
        elif destination != site and (
            login != confirmed or request.headers.get("origin") != site or request.redirected_from
        ):
            self.login_error = "First complete a real QA login on this build with the same account."
        else:
            self._submitted = True
            try:
                response = await route.fetch(max_redirects=0, timeout=15000)
            except PlaywrightError:
                self.login_error = "The QA login service did not respond."
            else:
                if 200 <= response.status < 300:
                    self._authenticated = destination
                    self.login_error = ""
                    await route.fulfill(response=response)
                    return
                self.login_error = f"QA login returned HTTP {response.status}. Check the account."
        await route.abort()

    async def install(
        self,
        context: BrowserContext,
        start_url: str,
        *,
        login_username: str | None = None,
        confirmed: LoginRoute | None = None,
    ) -> None:
        endpoint = origin(start_url)

        async def intercept(route: Route) -> None:
            request = route.request
            if request.method not in {"GET", "HEAD", "OPTIONS"}:
                await self._login(route, endpoint, login_username, confirmed)
                return
            if (
                request.method != "GET"
                or request.resource_type not in {"fetch", "xhr"}
                or urlsplit(request.url).path != self.path
            ):
                await route.continue_()
                return
            headers: dict[str, str] = {}
            if origin(request.url) != endpoint:
                if (
                    not self._authenticated
                    or origin(request.url) != self._authenticated
                    or request.headers.get("origin") != endpoint
                ):
                    await route.abort()
                    return
                headers = {
                    "Access-Control-Allow-Origin": endpoint,
                    "Access-Control-Allow-Credentials": "true",
                }
            await route.fulfill(
                status=self.status, content_type="application/json", headers=headers, body=self.body
            )
            self.used = True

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
    entry = option.entry_path.replace("{{fixture}}", option.reference)
    if entry and (
        not re.fullmatch(r"/[A-Za-z0-9_][A-Za-z0-9_./-]*", entry)
        or "//" in entry
        or {"..", "."}.intersection(entry.split("/"))
        or option.reference not in entry.split("/")
        or _SENSITIVE.search(entry)
    ):
        raise PreflightError("Use a same-site detail path with the mock record ID.")
    return WebMock(option.target, path, option.status, response, entry=entry)
