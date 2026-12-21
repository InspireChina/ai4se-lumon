"""Resolve a mobile test build without checking out the app repository."""

import asyncio
import hashlib
import os
import plistlib
import re
import shutil
import stat
import tarfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import urlencode, urlsplit
from xml.parsers.expat import ExpatError

from pydantic import BaseModel, Field, SecretStr, ValidationError

from lumon.auto_test.process import command
from lumon.errors import PreflightError
from lumon.workspace.model import RepositoryRecord

_LIMIT = 1024**3
_WORKFLOW = re.compile(r"/repos/([\w.-]+/[\w.-]+)/actions/workflows/([\w.-]+\.ya?ml)/?")
Mobile = Literal["ios", "android"]


class _BuildMetadata(BaseModel):
    sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    platform: Mobile
    native_key: str = Field(alias="nativeKey", pattern=r"^[a-f0-9]{64}$")
    source_key: str = Field(alias="sourceKey", pattern=r"^[a-f0-9]{64}$")
    ota: Literal["disabled", "manual"]


class _Repository(BaseModel):
    full_name: str


class _Run(BaseModel):
    id: int
    head_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    head_repository: _Repository
    head_branch: str
    path: str
    event: str
    status: str
    conclusion: str | None


class _Runs(BaseModel):
    workflow_runs: list[_Run]


class _Artifact(BaseModel):
    id: int
    expired: bool
    name: str
    digest: str | None = None
    size_in_bytes: int


class _Artifacts(BaseModel):
    artifacts: list[_Artifact]


@dataclass(frozen=True)
class _Download:
    url: str = field(repr=False)
    revision: str = ""
    sha256: str = ""
    size: int = 0


async def _curl(url: str, destination: Path, limit: int) -> None:
    # Keep credentials out of argv, inherited curl config, diagnostics and redirect hosts.
    process = await asyncio.create_subprocess_exec(
        "curl",
        "-q",
        "--globoff",
        "--silent",
        "--fail",
        "--location",
        "--max-redirs",
        "4",
        "--proto",
        "=https",
        "--proto-redir",
        "=https",
        "--max-filesize",
        str(limit),
        "--connect-timeout",
        "15",
        "--max-time",
        "300",
        "--output",
        str(destination),
        "--write-out",
        "%{http_code}",
        "--config",
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        status, _ = await process.communicate(f'url = "{url}"\n'.encode())
    except asyncio.CancelledError:
        if process.returncode is None:
            process.kill()
        await process.wait()
        raise
    if process.returncode or status != b"200":
        code = status.decode() if status.isdigit() else "unknown"
        raise PreflightError(f"Fetch URL failed (HTTP {code}). Check access, expiry and network.")


async def _latest(
    url: str, repo: RepositoryRecord, workflow: str, name: str, pinned: str, scratch: Path
) -> _Run:
    query = urlencode({"branch": repo.branch, "per_page": 1})
    selected = pinned
    for attempt in range(71):
        await _curl(f"{url}/runs?{query}", scratch, 2**21)
        runs = _Runs.model_validate_json(scratch.read_bytes()).workflow_runs
        if not runs:
            raise PreflightError("No workflow run for this repository branch.")
        run = runs[0]
        if (
            run.head_repository.full_name.lower() != name.lower()
            or run.head_branch != repo.branch
            or run.path != f".github/workflows/{workflow}"
            or run.event not in {"push", "workflow_dispatch"}
            or (selected and run.head_sha != selected)
        ):
            raise PreflightError("The workflow does not match the selected branch or revision.")
        selected = run.head_sha
        if run.status == "completed":
            if run.conclusion != "success":
                raise PreflightError("Latest mobile build failed. Check GitHub Actions.")
            return run
        if attempt < 70:
            await asyncio.sleep(30)
    raise PreflightError("Mobile build still in progress. Retry after GitHub Actions completes.")


async def _resolve(
    url: str, repo: RepositoryRecord, platform: Mobile, pinned: str, scratch: Path
) -> _Download:
    parts = urlsplit(url)
    match = _WORKFLOW.fullmatch(parts.path)
    if not match:
        return _Download(url)
    name, workflow = match.groups()
    host = (parts.hostname or "").removeprefix("api.")
    remote = repo.url.removesuffix(".git").rstrip("/")
    if (
        parts.query
        or not remote.lower().endswith(("/" + name.lower(), ":" + name.lower()))
        or not re.search(rf"(?:^|@|://){re.escape(host)}[:/]", remote, re.I)
    ):
        raise PreflightError("Fetch URL must match the registered GitHub repository.")
    run = await _latest(url.rstrip("/"), repo, workflow, name, pinned, scratch)
    base = f"https://{parts.netloc}/repos/{name}/actions"
    await _curl(f"{base}/runs/{run.id}/artifacts?per_page=100", scratch, 2**21)
    artifacts = _Artifacts.model_validate_json(scratch.read_bytes()).artifacts
    choices = [a for a in artifacts if not a.expired and not a.name.startswith("ios-dev-bundle-")]
    if len(choices) > 1:
        choices = [a for a in choices if a.name.lower().startswith(platform)]
    if len(choices) != 1:
        raise PreflightError("Expected one unexpired APK or simulator app. Check the build runner.")
    artifact = choices[0]
    digest = (artifact.digest or "").removeprefix("sha256:")
    if not re.fullmatch("[a-f0-9]{64}", digest) or not 0 < artifact.size_in_bytes <= _LIMIT:
        raise PreflightError("Invalid build size or missing SHA-256 digest.")
    return _Download(
        f"{base}/artifacts/{artifact.id}/zip", run.head_sha, digest, artifact.size_in_bytes
    )


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _safe_member(name: str, total: int) -> None:
    path = PurePosixPath(name)
    if total > 2 * _LIMIT or path.is_absolute() or ".." in path.parts or "\\" in name:
        raise PreflightError("Unsafe or oversized mobile archive.")


def _unpack_tar(path: Path, root: Path) -> None:
    total = 0
    with tarfile.open(path, "r:*") as archive:
        for member in archive:
            total += member.size
            _safe_member(member.name, total)
            if not (member.isfile() or member.isdir()):
                raise PreflightError("Unexpected link or device in simulator archive.")
            archive.extract(member, root, filter="data")


def _unpack(path: Path, root: Path, platform: Mobile) -> None:
    root.mkdir(mode=0o700)
    if not zipfile.is_zipfile(path):
        if platform == "ios":
            _unpack_tar(path, root)
            return
        raise PreflightError("Expected a valid Android APK or ZIP.")
    with zipfile.ZipFile(path) as archive:
        if platform == "android" and "AndroidManifest.xml" in archive.namelist():
            shutil.copyfile(path, root / "app.apk")
            return
        total = 0
        for item in archive.infolist():
            total += item.file_size
            _safe_member(item.filename, total)
            mode = item.external_attr >> 16
            if stat.S_ISLNK(mode) or item.flag_bits & 1:
                raise PreflightError("Unexpected link or encrypted build entry.")
            target = Path(archive.extract(item, root))
            if mode & 0o111 and not item.is_dir():
                target.chmod(0o700)
        if platform == "ios" and (root / "simulator.tar").is_file():
            _unpack_tar(root / "simulator.tar", root)


def _identity(root: Path, platform: Mobile, revision: str, pinned: str, digest: str) -> str:
    manifest = root / "mobile-build.json"
    if not manifest.exists():
        return revision or f"sha256:{digest}"
    if manifest.stat().st_size > 4096:
        raise PreflightError("Invalid mobile build manifest.")
    build = _BuildMetadata.model_validate_json(manifest.read_bytes())
    expected = revision or pinned
    if build.platform != platform or (expected and build.sha != expected):
        raise PreflightError("Mobile build manifest does not match the platform or revision.")
    # Only GitHub identifies the revision independently of what the archive declares.
    identity = revision or f"sha256:{digest}"
    return f"{identity} · OTA {build.ota}"


async def fetch_build(
    secret: SecretStr,
    repository: RepositoryRecord,
    platform: Mobile,
    root: Path,
    cache: Path,
    pinned: str = "",
) -> str:
    """Return the verified workflow revision or a content fingerprint for direct links."""
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        with TemporaryDirectory(dir=cache) as temp:
            scratch = Path(temp) / "download"
            source = await _resolve(
                secret.get_secret_value(), repository, platform, pinned, scratch
            )
            cached = cache / source.sha256
            if (
                source.sha256
                and cached.is_file()
                and cached.stat().st_size == source.size
                and await asyncio.to_thread(_digest, cached) == source.sha256
            ):
                path = cached
                digest = source.sha256
            else:
                await _curl(source.url, scratch, _LIMIT)
                digest = await asyncio.to_thread(_digest, scratch)
                if source.sha256 and (
                    digest != source.sha256 or scratch.stat().st_size != source.size
                ):
                    raise PreflightError("GitHub artifact verification failed. Rebuild the app.")
                path = scratch
                if source.sha256:
                    os.replace(scratch, cached)
                    path = cached
            await asyncio.to_thread(_unpack, path, root, platform)
            return _identity(root, platform, source.revision, pinned, digest)
    except (OSError, ValidationError, tarfile.TarError, zipfile.BadZipFile, NotImplementedError):
        raise PreflightError(
            "Cannot read mobile build. Check curl and the artifact format."
        ) from None


def _apk_signer() -> str:
    if binary := shutil.which("apksigner"):
        return binary
    home = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    sdk = Path(home) if home else Path.home() / "Library/Android/sdk"
    tools = [
        path
        for path in (sdk / "build-tools").glob("*/apksigner")
        if re.fullmatch(r"\d+(?:\.\d+)*", path.parent.name) and os.access(path, os.X_OK)
    ]
    if not tools:
        raise PreflightError("Install Android SDK Build Tools with apksigner.")
    return str(max(tools, key=lambda path: tuple(map(int, path.parent.name.split(".")))))


async def verified_product(root: Path, platform: Mobile, bundle_id: str) -> Path:
    suffix = ".apk" if platform == "android" else ".app"
    products = list(root.rglob("*" + suffix))
    if len(products) != 1 or products[0].resolve() != products[0]:
        raise PreflightError("Expected one local APK or simulator app.")
    product = products[0]
    if platform == "android":
        if not product.is_file():
            raise PreflightError("Expected an APK file.")
        await command((_apk_signer(), "verify", str(product)), label="Verify APK signature")
    else:
        try:
            with (product / "Info.plist").open("rb") as stream:
                info = _SimulatorInfo.model_validate(plistlib.load(stream))
        except (OSError, ValueError, ExpatError):
            raise PreflightError("Invalid simulator app metadata.") from None
        if bundle_id and info.bundle != bundle_id:
            raise PreflightError("Simulator bundle ID does not match the configured app.")
        await command(
            ("codesign", "--verify", "--deep", str(product)), label="Verify app signature"
        )
    return product


class _SimulatorInfo(BaseModel):
    platform: Literal["iphonesimulator"] = Field(alias="DTPlatformName")
    bundle: str = Field(alias="CFBundleIdentifier", pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
