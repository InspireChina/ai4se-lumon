"""Isolated Web login and rollout checks for Auto Test."""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Route, async_playwright

from lumon.auto_test.codex_runner import CodexTestRunner
from lumon.auto_test.config import AutoTestSettings
from lumon.auto_test.deployment import require_deployments
from lumon.auto_test.process import CommandFailed
from lumon.auto_test.rollout import Cluster, cluster_for
from lumon.auto_test.runtime import TestRuntime as Runtime
from lumon.auto_test.sources import Sources
from lumon.auto_test.web_mock import LoginRoutes, WebMock
from lumon.capabilities.catalog import CapabilityCatalog
from lumon.errors import PreflightError

_SITE = "http://127.0.0.1:4100"
_API = "https://qa.example.test"
_LOGIN = _API + "/gateway/auth/portal/fake"


def _request(url: str = _LOGIN, method: str = "POST") -> Mock:
    return Mock(
        url=url,
        method=method,
        resource_type="xhr",
        post_data_json={"id": "reader"},
        headers={"origin": _SITE},
        redirected_from=None,
        frame=Mock(url=_SITE),
        service_worker=None,
    )


def test_mock_uses_only_a_confirmed_login_on_this_build_and_account() -> None:
    async def exercise() -> None:
        routes = LoginRoutes()
        observer = routes.observe(_SITE, "QA-1", "reader")
        response = Mock(request=_request(), status=200, from_service_worker=False)
        observer.response(response)
        assert routes.lookup("QA-1") is None
        observer.arm_login("reader")
        observer.response(Mock(request=_request(), status=401))
        observer.response(
            Mock(
                request=_request(_LOGIN.replace("qa.", "prod.")),
                status=200,
                from_service_worker=False,
            )
        )
        assert routes.lookup("QA-1") is None
        response.request.headers = {}
        observer.response(response)
        assert routes.lookup("QA-2") is None
        assert LoginRoutes().lookup("QA-1") is None
        mock = WebMock(None, "/reports/42", 200, "{}")
        context = Mock(route=AsyncMock())
        await mock.install(context, _SITE, login_username="reader", confirmed=routes.lookup("QA-1"))

        async def send(req: Mock) -> Mock:
            route = Mock(
                request=req,
                fetch=AsyncMock(return_value=Mock(status=200)),
                fulfill=AsyncMock(),
                abort=AsyncMock(),
                continue_=AsyncMock(),
            )
            await context.route.await_args.args[1](route)
            return route

        assert (await send(_request())).abort.await_count
        mock.arm_login("reader")
        for url in [_LOGIN + "?redirect=1", _API + "/login", _LOGIN.replace("qa.", "prod.")]:
            assert (await send(_request(url))).abort.await_count
        other = _request()
        other.headers = {"origin": "https://unrelated.example"}
        assert (await send(other)).abort.await_count
        extra = _request()
        extra.post_data_json = {"id": "reader", "password": "unexpected"}
        assert (await send(extra)).abort.await_count
        accepted = await send(_request())
        accepted.fetch.assert_awaited_once_with(max_redirects=0, timeout=15000)
        assert not mock.used
        assert (await send(_request())).abort.await_count
        assert (await send(_request(_API + "/reports/42", "POST"))).abort.await_count
        hit = await send(_request(_API + "/reports/42", "GET"))
        assert (
            mock.used
            and hit.fulfill.await_args.kwargs["headers"]["Access-Control-Allow-Origin"] == _SITE
        )
        observer.response(
            Mock(request=_request(_API + "/login"), status=200, from_service_worker=False)
        )
        assert routes.lookup("QA-1") is None

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "mode",
    [
        "ready",
        "tag",
        "mismatch",
        "stale",
        "partial",
        "ambiguous",
        "uncertain",
        "wrong-env",
        "timeout",
        "forbidden",
        "mixed",
    ],
)
def test_live_rollout_precedes_agent_and_requires_exact_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    catalog = CapabilityCatalog(tmp_path)
    catalog.create(
        '---\nid = "kubectl"\nname = "K8S"\nenabled = true\nbrief = "QA"\n---\n'
        "kubectl --context team-dev get pods -A\n"
    )
    sha = "a" * 40
    image = "b" * 40 if mode == "mismatch" else sha
    if mode == "uncertain":
        image = "128"
    if mode == "tag":
        image = "release-" + sha
    ns = "team-prod" if mode == "wrong-env" else "team-dev"
    observed = "1" if mode == "stale" else "2"
    updated = "1" if mode == "partial" else "2"
    row = f"{ns}|inventory|2|{observed}|2|2|{updated}|2|2|-|-|"
    row += f"inventory=registry.local/inventory:{image},"
    if mode == "ambiguous":
        row += "\n" + row
    if mode == "mixed":
        row = row.replace("|-|-|", f"|{'b' * 40}|-|")
    read = AsyncMock(return_value=row.encode())
    if mode == "timeout":
        read.side_effect = TimeoutError()
    if mode == "forbidden":
        read.side_effect = CommandFailed("secret", 1, "Forbidden: private")
    monkeypatch.setattr("lumon.auto_test.rollout.command", read)
    monkeypatch.setattr(Sources, "pin", AsyncMock(return_value=Mock(revision=Mock(sha=sha))))
    runner = Mock(spec=CodexTestRunner)

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(AutoTestSettings(), Sources(tmp_path, "run"), tmp_path, stack)
            for _ in range(2):
                if mode in ("ready", "tag"):
                    await require_deployments(runtime, runner, ("inventory",), {"development"})
                    assert runtime.verified_deployments == {("inventory", "development")}
                else:
                    with pytest.raises(PreflightError) as exc:
                        await require_deployments(runtime, runner, ("inventory",), {"development"})
                    assert "private" not in str(exc.value)
                    assert not runtime.verified_deployments
            read.assert_awaited_once()
            assert read.await_args
            argv = read.await_args.args[0]
            assert "team-dev" in argv and "metadata.name=inventory" in argv
            assert not any("secret" in item for item in argv)
            runner.session.assert_not_called()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "scenario",
    [
        "verified",
        "wrong_job",
        "wrong_git",
        "wrong_build",
        "no_push",
        "failed",
        "short",
        "redirect",
        "wrong_image",
    ],
)
def test_numeric_tag_needs_the_deployed_image_pipeline_and_exact_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, scenario: str
) -> None:
    catalog = CapabilityCatalog(tmp_path)
    for key, text in (
        ("kubectl", "kubectl --context team-dev -n team-dev get deployments"),
        ("jenkins-cli", "Read QA builds."),
    ):
        catalog.create(
            f'---\nid = "{key}"\nname = "Reader {key}"\nenabled = true\nbrief = "QA"\n---\n{text}\n'
        )
    image = "registry.local/inventory:128"
    read = AsyncMock(
        return_value=f"team-dev|inventory|2|2|1|1|1|1|1|-|-|inventory={image},".encode()
    )
    monkeypatch.setattr("lumon.auto_test.rollout.command", read)
    sha = "a" * 40
    pin = Mock(revision=Mock(sha=sha), repository=Mock(url="git@code.test:team/inventory.git"))
    monkeypatch.setattr(Sources, "pin", AsyncMock(return_value=pin))
    push = 'sh "docker push registry.local/inventory:${BUILD_ID}"'
    if scenario == "no_push":
        push = "build only"
    if scenario == "wrong_image":
        push = push.replace("inventory", "other")
    monkeypatch.setattr(Sources, "context", AsyncMock(return_value=push))
    monkeypatch.setenv("JENKINS_URL", "https://ci.test")
    monkeypatch.delenv("JENKINS_USER_ID", raising=False)
    monkeypatch.delenv("JENKINS_API_TOKEN", raising=False)
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        assert request.method == "GET" and request.url.path == "/job/inventory/128/api/json"
        if scenario == "redirect":
            return httpx.Response(302, headers={"location": "https://other.invalid"})
        remote = "other" if scenario == "wrong_job" else "inventory"
        revision = "b" * 40 if scenario == "wrong_git" else sha
        if scenario == "short":
            revision = sha[:8]
        return httpx.Response(
            200,
            json={
                "number": 77 if scenario == "wrong_build" else 128,
                "building": False,
                "result": "FAILURE" if scenario == "failed" else "SUCCESS",
                "actions": [
                    {},
                    {
                        "lastBuiltRevision": {"SHA1": revision},
                        "remoteUrls": [f"https://code.test/team/{remote}"],
                    },
                ],
            },
        )

    client = httpx.AsyncClient

    def scoped_client(
        *, trust_env: bool, follow_redirects: bool, timeout: float
    ) -> httpx.AsyncClient:
        assert not trust_env and not follow_redirects
        return client(transport=httpx.MockTransport(handle), timeout=timeout)

    monkeypatch.setattr(httpx, "AsyncClient", scoped_client)

    async def exercise() -> None:
        async with AsyncExitStack() as stack:
            runtime = Runtime(AutoTestSettings(), Sources(tmp_path, "run"), tmp_path, stack)
            runner = Mock(spec=CodexTestRunner)
            if scenario == "verified":
                await require_deployments(runtime, runner, ("inventory",), {"development"})
                assert runtime.verified_deployments == {("inventory", "development")}
            else:
                with pytest.raises(PreflightError):
                    await require_deployments(runtime, runner, ("inventory",), {"development"})
                assert not runtime.verified_deployments
            runner.session.assert_not_called()

    asyncio.run(exercise())
    assert len(calls) == int(scenario not in {"no_push", "wrong_image"})


def test_cluster_mapping_must_be_explicit_and_unique() -> None:
    example = (
        'export DEMO_CONFIG="$HOME/.kube/demo"\n'
        'kubectl --kubeconfig "$DEMO_CONFIG" --context demo-dev get pods -A\n'
        "kubectl --context demo-prod get pods -A"
    )
    assert cluster_for(example, "development") == Cluster("demo-dev", None, "demo")
    assert cluster_for(example, "uat") is None
    assert cluster_for("kubectl --context prod-dev get pods -A", "development") is None
    assert cluster_for("kubectl --context team-dev get pods -n team-prod", "development") is None
    with pytest.raises(PreflightError, match="Multiple"):
        cluster_for(example + "\nkubectl --context other-dev get pods -A", "development")


@pytest.mark.parametrize("status", [302, 401, 503])
def test_login_errors_are_actionable_and_never_replay(status: int) -> None:
    async def exercise() -> None:
        mock = WebMock(None, "/list", 200, "{}")
        context = Mock(route=AsyncMock())
        await mock.install(context, _SITE, login_username="reader")
        mock.arm_login("reader")
        route = Mock(
            request=_request(_SITE + "/login"),
            abort=AsyncMock(),
            fetch=AsyncMock(return_value=Mock(status=status)),
            fulfill=AsyncMock(),
        )
        intercept = context.route.await_args.args[1]
        await intercept(route)
        assert str(status) in mock.login_error
        assert "reader" not in mock.login_error
        await intercept(route)
        route.fetch.assert_awaited_once()
        route.fulfill.assert_not_awaited()
        assert not mock.used

    asyncio.run(exercise())


def test_observe_real_chromium_response_without_recording_credentials() -> None:
    async def exercise() -> None:
        async with async_playwright() as playwright:
            try:
                browser = await playwright.chromium.launch(timeout=10000)
            except PlaywrightError as exc:
                if "bootstrap_check_in" in str(exc) or "Executable doesn't exist" in str(exc):
                    pytest.skip("Local Chromium is unavailable or sandboxed.")
                raise
            async with browser:
                page = await browser.new_page()

                async def fake_service(route: Route) -> None:
                    if route.request.url == _SITE + "/":
                        await route.fulfill(content_type="text/html", body="<main>QA</main>")
                    elif route.request.url == _LOGIN:
                        await route.fulfill(
                            status=200, headers={"Access-Control-Allow-Origin": _SITE}, body="OK"
                        )
                    else:
                        await route.abort()

                await page.route("**/*", fake_service)
                routes = LoginRoutes()
                observer = routes.observe(_SITE, "QA-1", "reader")
                page.on("response", observer.response)
                await page.goto(_SITE)
                observer.arm_login("reader")
                await page.evaluate(
                    """url=>fetch(url, {method:"POST",
                    headers:{"Content-Type":"application/x-www-form-urlencoded"},
                    body:"id=reader"}).then(r=>r.text())""",
                    _LOGIN,
                )
                login = routes.lookup("QA-1")
                assert login and login.url == _LOGIN and login.fields == ("id",)
                assert "reader" not in repr(routes)

    asyncio.run(exercise())
