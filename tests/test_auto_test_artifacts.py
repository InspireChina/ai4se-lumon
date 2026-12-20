"""Offline tests of credential-safe workflow resolution and archive handling."""

import asyncio
import hashlib
import io
import json
import tarfile
from pathlib import Path
from unittest.mock import AsyncMock
from zipfile import ZipFile

import pytest
from pydantic import SecretStr, ValidationError

from lumon.auto_test import artifacts
from lumon.auto_test.artifacts import fetch_build
from lumon.auto_test.config import PlatformEnvironment
from lumon.errors import PreflightError
from lumon.workspace.model import RepositoryRecord

_REPO = RepositoryRecord("mobile", "git@git.example:team/mobile.git", "mobile", "release")
_URL = SecretStr(
    "https://bot:fake-token@api.git.example/repos/team/mobile/actions/workflows/build.yml"
)
_SHA = "a" * 40


def _archive(name: str, content: bytes) -> bytes:
    buffer = io.BytesIO()
    with ZipFile(buffer, "w") as file:
        file.writestr(name, content)
    return buffer.getvalue()


def _workflow(monkeypatch: pytest.MonkeyPatch, *, invalid: str = "") -> list[str]:
    archive = _archive("out/test.apk", b"test")
    if invalid in ("manifest", "stale", "platform"):
        manifest = {
            "platform": "ios" if invalid == "platform" else "android",
            "sha": "b" * 40 if invalid == "stale" else _SHA,
            "nativeKey": "e" * 64,
            "sourceKey": "f" * 64,
            "ota": "disabled",
        }
        output = io.BytesIO(archive)
        with ZipFile(output, "a") as file:
            file.writestr("mobile-build.json", json.dumps(manifest))
        archive = output.getvalue()
    calls: list[str] = []

    async def download(url: str, dest: Path, limit: int) -> None:
        calls.append(url)
        if "/runs?" in url:
            assert "branch=release" in url
            pending = invalid == "wait" and len(calls) == 1
            dest.write_text(
                json.dumps(
                    {
                        "workflow_runs": [
                            {
                                "id": 19,
                                "head_sha": _SHA,
                                "head_repository": {"full_name": "team/mobile"},
                                "head_branch": "release",
                                "path": ".github/workflows/build.yml",
                                "event": "pull_request" if invalid == "pr" else "push",
                                "status": "in_progress" if pending else "completed",
                                "conclusion": "failure" if invalid == "failed" else "success",
                            }
                        ]
                    }
                )
            )
        elif "/runs/19/artifacts?" in url:
            item = {
                "id": 42,
                "name": "android-dev-apk",
                "expired": invalid == "expired",
                "digest": "sha256:" + hashlib.sha256(archive).hexdigest(),
                "size_in_bytes": len(archive),
            }
            dest.write_text(
                json.dumps({"artifacts": [item, item] if invalid == "ambiguous" else [item]})
            )
        else:
            assert url.endswith("/artifacts/42/zip")
            dest.write_bytes(archive if invalid != "corrupt" else b"changed")

    monkeypatch.setattr(artifacts, "_curl", download)
    monkeypatch.setattr(asyncio, "sleep", AsyncMock())
    return calls


def test_mobile_cache_rechecks_run_and_redownloads_corruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _workflow(monkeypatch, invalid="wait")
    cache = tmp_path / "cache"
    for i in range(3):
        if i == 2:
            next(cache.iterdir()).write_bytes(b"invalid")
        out = tmp_path / str(i)
        assert asyncio.run(fetch_build(_URL, _REPO, "android", out, cache, _SHA)) == _SHA
        assert (out / "out/test.apk").read_bytes() == b"test"
    assert sum(url.endswith("/zip") for url in calls) == 2
    assert len(calls) == 9


@pytest.mark.parametrize("failure", ["expired", "ambiguous", "corrupt", "pr", "failed", "revision"])
def test_never_install_unverified_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _workflow(monkeypatch, invalid=failure)
    pinned = "b" * 40 if failure == "revision" else _SHA
    with pytest.raises(PreflightError) as error:
        asyncio.run(
            fetch_build(_URL, _REPO, "android", tmp_path / "out", tmp_path / "cache", pinned)
        )
    assert "fake-token" not in str(error.value)
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("path", ["/absolute", "../elsewhere.apk", "a/../../file"])
def test_reject_outside_archive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    async def download(url: str, dest: Path, limit: int) -> None:
        dest.write_bytes(_archive(path, b"x"))

    monkeypatch.setattr(artifacts, "_curl", download)
    with pytest.raises(PreflightError, match="Unsafe"):
        asyncio.run(
            fetch_build(
                SecretStr("https://example.test/file.zip"),
                _REPO,
                "android",
                tmp_path / "out",
                tmp_path / "cache",
            )
        )


def test_simulator_tar_in_github_zip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as tar:
        item = tarfile.TarInfo("./Simulator.app/Executable")
        item.mode = 0o755
        item.size = 2
        tar.addfile(item, io.BytesIO(b"ok"))

    async def download(url: str, dest: Path, limit: int) -> None:
        dest.write_bytes(_archive("simulator.tar", data.getvalue()))

    monkeypatch.setattr(artifacts, "_curl", download)
    out = tmp_path / "out"
    identity = asyncio.run(
        fetch_build(
            SecretStr("https://example.test/simulator.zip"), _REPO, "ios", out, tmp_path / "cache"
        )
    )
    assert identity.startswith("sha256:")
    assert (out / "Simulator.app/Executable").stat().st_mode & 0o100


@pytest.mark.parametrize(
    "url",
    ["http://example.test/file", 'https://host/a"', "https://host/a\nnext", "file:///tmp/app.apk"],
)
def test_validate_fetch_url(url: str) -> None:
    with pytest.raises(ValidationError):
        PlatformEnvironment(name="DEV", kind="development", fetch_url=SecretStr(url))


def test_no_credential_in_process_or_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    process = AsyncMock()
    process.returncode = 22
    process.communicate.return_value = (b"401", None)
    launch = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    with pytest.raises(PreflightError, match="401") as error:
        asyncio.run(fetch_build(_URL, _REPO, "android", tmp_path / "out", tmp_path / "cache"))
    assert launch.call_args.args[0] == "curl"
    assert "fake-token" not in str(launch.call_args) + str(error.value)
    assert b"fake-token" in process.communicate.call_args.args[0]


@pytest.mark.parametrize("mode", ["manifest", "stale", "platform"])
def test_workflow_manifest_must_match_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    _workflow(monkeypatch, invalid=mode)
    fetch = fetch_build(_URL, _REPO, "android", tmp_path / "out", tmp_path / "cache")
    if mode == "manifest":
        assert asyncio.run(fetch) == f"{_SHA} · OTA disabled"
    else:
        with pytest.raises(PreflightError, match="manifest"):
            asyncio.run(fetch)
