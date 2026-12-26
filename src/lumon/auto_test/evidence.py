"""Copy a bounded local media file into a run before trusting its contents."""

import asyncio
import hashlib
import os
import stat
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

from PIL import Image
from pydantic import Field, JsonValue, TypeAdapter, ValidationError

from lumon.auto_test.config import ProfileName
from lumon.auto_test.diagnostics import TestRedactor, redact_diagnostic
from lumon.auto_test.model import (
    AC_ID_PATTERN,
    Artifact,
    BackendEvidenceRecord,
    CasePlatform,
    EvidencePurpose,
    Record,
    TestRun,
)
from lumon.auto_test.process import command
from lumon.auto_test.report import Mode
from lumon.errors import PreflightError

_MIB = 1024 * 1024
_JSON = TypeAdapter[JsonValue](JsonValue)


class Attachment(Record):
    action: Literal["attach"] = "attach"
    file: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,140}\.(png|mp4|webm|json)$")
    case_id: str = Field(pattern=r"^TC-0(?:0[1-9]|[1-7][0-9]|80)$")
    platform: CasePlatform
    mode: Mode
    target: ProfileName | None = None
    step: int | None = Field(default=None, ge=1, le=12)
    attempt: int = Field(default=1, ge=1, le=999)
    purpose: EvidencePurpose = "acceptance"
    ac: tuple[Annotated[str, Field(pattern=AC_ID_PATTERN)], ...] = Field(
        min_length=1, max_length=12
    )


def _copy(source: Path, destination: Path, limit: int, redact: TestRedactor) -> str:
    if (
        source.parent.resolve() != source.parent
        or destination.parent.resolve() != destination.parent
    ):
        raise PreflightError("Unsafe Auto Test media directory.")
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= limit:
            raise PreflightError("Use a regular non-empty file within the media size limit.")
        digest = hashlib.sha256()
        with destination.open("xb") as output:
            destination.chmod(0o600)
            while chunk := stream.read(_MIB):
                if output.tell() + len(chunk) > limit:
                    raise PreflightError("Auto Test evidence exceeds the size limit.")
                output.write(chunk)
                digest.update(chunk)
            if output.tell() != info.st_size:
                raise PreflightError("Evidence changed during attachment.")
    if redact.contains_secret(destination):
        raise PreflightError("Remove credentials from media before attachment.")
    return digest.hexdigest()


def _check_png(path: Path) -> None:
    try:
        with Image.open(path, formats=["PNG"]) as image:
            if image.width * image.height > 32_000_000 or getattr(image, "is_animated", False):
                raise PreflightError("Use a still PNG up to 32 megapixels.")
            image.verify()
        with Image.open(path, formats=["PNG"]) as image:
            image.load()
            rgba = image.convert("RGBA")
            if not rgba.getbbox() or rgba.getcolors(maxcolors=1) is not None:
                raise PreflightError("Blank screenshot. Capture the visible test result again.")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise PreflightError("Invalid PNG screenshot.") from exc


def _check_backend_json(path: Path, purpose: EvidencePurpose, redact: TestRedactor) -> str | None:
    try:
        raw = path.read_bytes().decode("utf-8")
        if purpose == "acceptance":
            record = BackendEvidenceRecord.model_validate_json(raw)
            return redact_diagnostic(record.summary_line(), redact)[:500]
        _JSON.validate_json(raw)
        try:
            record = BackendEvidenceRecord.model_validate_json(raw)
        except ValidationError:
            return None
        return redact_diagnostic(record.summary_line(), redact)[:500]
    except (OSError, UnicodeDecodeError, ValueError, ValidationError) as exc:
        if purpose == "acceptance":
            raise PreflightError(
                "Invalid backend acceptance JSON. Include environment, source, action and observed."
            ) from exc
        raise PreflightError("Invalid JSON backend evidence.") from exc


async def archive(
    run: TestRun, request: Attachment, inbox: Path, evidence: Path, redact: TestRedactor
) -> Artifact:
    simulated = request.mode == "mock"
    for item in run.pending_evidence:
        if item.case_id == request.case_id and item.simulated != simulated:
            raise PreflightError("Keep real and mock evidence in separate cases.")
    suffix = Path(request.file).suffix
    screenshot = suffix == ".png"
    backend_record = suffix == ".json"
    if backend_record and request.platform != "backend":
        raise PreflightError("Attach JSON evidence with --platform backend.")
    if not backend_record and request.platform == "backend":
        raise PreflightError("Backend evidence must be a .json file.")
    available = 1024 * _MIB - sum(item.size for item in run.pending_evidence)
    file_limit = (1 if backend_record else (16 if screenshot else 100)) * _MIB
    limit = min(available, file_limit)
    if len(run.pending_evidence) >= 240 or limit <= 0:
        raise PreflightError("Auto Test evidence quota reached.")
    path = evidence / f"{request.case_id}-{uuid4().hex}{suffix}"
    saved = False
    summary: str | None = None
    try:
        digest = await asyncio.to_thread(_copy, inbox / request.file, path, limit, redact)
        for item in run.pending_evidence:
            if item.sha256 != digest:
                continue
            if item.simulated != simulated:
                raise PreflightError("Cannot change the mode of attached evidence.")
            if (
                item.case_id == request.case_id
                and item.platform == request.platform
                and item.target == request.target
                and item.step == request.step
                and item.attempt == request.attempt
                and item.purpose == request.purpose
                and set(item.ac_refs) == set(request.ac)
            ):
                return item
            raise PreflightError(
                "Evidence already attached. Capture a new file for this case and step."
            )
        if backend_record:
            summary = await asyncio.to_thread(_check_backend_json, path, request.purpose, redact)
        elif screenshot:
            await asyncio.to_thread(_check_png, path)
        else:
            format_name = "mov" if suffix == ".mp4" else "matroska"
            await command(
                (
                    "ffmpeg",
                    "-nostdin",
                    "-xerror",
                    "-abort_on",
                    "empty_output",
                    "-protocol_whitelist",
                    "file",
                    "-f",
                    format_name,
                    "-i",
                    str(path),
                    "-map",
                    "0:v:0",
                    "-frames:v",
                    "1",
                    "-f",
                    "null",
                    "-",
                ),
                label="Validate video",
            )
        kind: Literal["screenshot", "video", "record"] = (
            "record" if backend_record else ("screenshot" if screenshot else "video")
        )
        receipt = Artifact(
            filename=path.name,
            kind=kind,
            size=path.stat().st_size,
            case_id=request.case_id,
            platform=request.platform,
            target=request.target,
            step=request.step,
            attempt=request.attempt,
            purpose=request.purpose,
            ac_refs=request.ac,
            simulated=simulated,
            sha256=digest,
            summary=summary,
        )
        saved = True
        return receipt
    finally:
        if not saved and evidence.resolve() == evidence:
            path.unlink(missing_ok=True)
