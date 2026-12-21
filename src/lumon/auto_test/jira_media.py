"""Upgrade a verified TWG reply in place. Never create a second comment here."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import UUID

import httpx
from pydantic import BaseModel

from lumon.auto_test.jira_report import Report, previews
from lumon.auto_test.model import Artifact, TestRun
from lumon.auto_test.process import command
from lumon.errors import PreflightError
from lumon.tools.twg_jira import resolve_twg_binary

type Node = dict[str, object]


async def prepare_recording(run: TestRun, evidence: Path) -> TestRun:
    """Finalize only the selected WebM before publication."""
    video = next((file for file in previews(run) if file.kind == "video"), None)
    if not video or not video.filename.endswith(".webm"):
        return run
    converted = await _encode_webm(video, evidence)
    if converted is None:
        return run
    results = list(run.results)
    for index, case in enumerate(results):
        if video not in case.artifacts:
            continue
        artifacts = tuple(converted if item == video else item for item in case.artifacts)
        observations = tuple(
            item.model_copy(update={"recording": converted.filename})
            if item.recording == video.filename
            else item
            for item in case.observations
        )
        results[index] = case.model_copy(
            update={"artifacts": artifacts, "observations": observations}
        )
    return run.model_copy(update={"results": tuple(results)})


async def _encode_webm(video: Artifact, evidence: Path) -> Artifact | None:
    encoder = shutil.which("ffmpeg")
    if not encoder:
        return None
    source = evidence / video.filename
    destination = source.with_suffix(".mp4")
    try:
        if source.is_symlink() or source.stat().st_size != video.size or destination.exists():
            return None
        with TemporaryDirectory(dir=evidence) as directory:
            encoded = Path(directory) / "preview.mp4"
            await command(
                (
                    encoder,
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-i",
                    str(source),
                    "-an",
                    "-map_metadata",
                    "-1",
                    "-vf",
                    "pad=ceil(iw/2)*2:ceil(ih/2)*2",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-pix_fmt",
                    "yuv420p",
                    "-movflags",
                    "+faststart",
                    str(encoded),
                ),
                label="Encode Jira recording",
                timeout=60,
            )
            size = encoded.stat().st_size
            if size <= 100:
                return None
            encoded.chmod(0o600)
            encoded.replace(destination)
    except (OSError, PreflightError):
        # A preview is optional. A failed conversion must never invalidate a test.
        return None
    with destination.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return video.model_copy(update={"filename": destination.name, "size": size, "sha256": digest})


class PreviewError(PreflightError):
    def __init__(self) -> None:
        super().__init__("Jira could not confirm inline evidence. Check the existing comment.")


class _Profile(BaseModel):
    site: str
    user: str
    userId: str


class _Profiles(BaseModel):
    profiles: tuple[_Profile, ...]


class _Response(BaseModel):
    data: _Profiles


def _identity(binary: str, site: str, author: str) -> str:
    profile = subprocess.run(
        [
            resolve_twg_binary(binary),
            "auth",
            "profile",
            "list",
            "--output",
            "json",
            "--output-summary",
            "none",
        ],
        check=True,
        capture_output=True,
        timeout=10,
        stdin=subprocess.DEVNULL,
    )
    profiles = _Response.model_validate_json(profile.stdout).data.profiles
    for item in profiles:
        if item.site == site and item.userId == author and "@" in item.user:
            return item.user
    raise PreviewError()


@dataclass(frozen=True)
class Media:
    identifier: str
    width: int
    height: int

    def block(self, caption: str) -> Node:
        attrs = {
            "type": "file",
            "id": self.identifier,
            "collection": "",
            "alt": caption,
            "width": self.width,
            "height": self.height,
        }
        return {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [{"type": "media", "attrs": attrs}],
        }


def _text(text: str, mark: Node | None = None) -> Node:
    node: Node = {"type": "text", "text": text}
    if mark:
        node["marks"] = [mark]
    return node


def _paragraph(*content: Node) -> Node:
    return {"type": "paragraph", "content": list(content)}


def document(report: Report, media: dict[str, Media], *, blocker_root: bool) -> Node:
    content: list[Node] = [
        {"type": "heading", "attrs": {"level": 3}, "content": [_text(report.title)]}
    ]
    if report.counts:
        content.append(_paragraph(_text(report.counts)))
    if report.finding:
        content.append(_paragraph(_text(report.finding)))
    for label, text in report.lines:
        content.append(_paragraph(_text(label, {"type": "strong"}), _text("  " + text)))
    for section in report.sections:
        content.append(_paragraph(_text(section.heading, {"type": "strong"})))
        if section.note:
            content.append(_paragraph(_text(section.note)))
        items = [
            {"type": "listItem", "content": [_paragraph(_text(item))]} for item in section.items
        ]
        content.append({"type": "bulletList", "content": items})
    links: list[Node] = []
    evidence: list[Node] = []
    for caption, url in report.links:
        link = _text(caption, {"type": "link", "attrs": {"href": url}})
        preview = media.get(url.rsplit("/", 1)[-1])
        if preview:
            # Keep the stable attachment URL accessible even when Jira cannot play the file.
            evidence.extend((_paragraph(link), preview.block(caption)))
        else:
            if links:
                links.append(_text("  ·  "))
            links.append(link)
    if links:
        content.append(_paragraph(*links))
    if evidence and report.preview_title:
        content.append(_paragraph(_text(report.preview_title, {"type": "strong"})))
    content.extend(evidence)
    trace = [_paragraph(_text(report.marker)), _paragraph(_text(report.revision))]
    if blocker_root:
        trace.insert(0, _paragraph(_text("Lumon Auto Test blocker")))
    content.append({"type": "expand", "attrs": {"title": "Lumon Auto Test"}, "content": trace})
    return {"type": "doc", "version": 1, "content": content}


def _object(value: object) -> Node:
    if not isinstance(value, dict):
        raise PreviewError()
    return cast(Node, value)


def _texts(node: Node) -> list[str]:
    if node.get("type") == "text":
        texts = [str(node.get("text"))]
        marks = node.get("marks")
        if isinstance(marks, list):
            for mark in cast(list[object], marks):
                link = _object(mark)
                if link.get("type") == "link":
                    texts.append(str(_object(link.get("attrs")).get("href")))
        return texts
    content = node.get("content")
    if not isinstance(content, list):
        return []
    return [text for child in cast(list[object], content) for text in _texts(_object(child))]


def _media_ids(node: Node) -> list[str]:
    if node.get("type") == "media":
        return [str(_object(node.get("attrs")).get("id"))]
    content = node.get("content")
    if not isinstance(content, list):
        return []
    return [
        identifier
        for child in cast(list[object], content)
        for identifier in _media_ids(_object(child))
    ]


async def media_id(client: httpx.AsyncClient, attachment: str) -> str:
    if not attachment.isdecimal():
        raise PreviewError()
    # The Location contains a short-lived signature. Never follow, store or log it.
    async with client.stream(
        "GET", f"attachment/content/{attachment}", follow_redirects=False
    ) as response:
        if response.status_code not in (302, 303, 307):
            raise PreviewError()
        url = httpx.URL(response.headers.get("location", ""))
        match = re.fullmatch(r"/file/([a-f0-9-]{36})/binary", url.path)
        if not match or url.host != "api.media.atlassian.com" or url.scheme != "https":
            raise PreviewError()
        return str(UUID(match[1]))


async def replace_verified(
    client: httpx.AsyncClient, issue: str, original: Node, body: Node
) -> None:
    identifier = str(original.get("id"))
    if not identifier.isdecimal():
        raise PreviewError()
    path = f"issue/{issue}/comment/{identifier}"
    current = _object((await client.get(path)).raise_for_status().json())
    if any(
        current.get(field) != original.get(field) for field in ("id", "parentId", "body", "updated")
    ):
        raise PreviewError()
    (await client.put(path, json={"body": body})).raise_for_status()
    saved = _object((await client.get(path)).raise_for_status().json())
    if saved.get("parentId") != original.get("parentId") or saved.get("id") != identifier:
        raise PreviewError()
    stored = _object(saved.get("body"))
    if _media_ids(stored) != _media_ids(body) or _texts(stored) != _texts(body):
        raise PreviewError()


async def embed(
    site: str,
    binary: str,
    issue: str,
    original: Node,
    report: Report,
    sizes: dict[str, tuple[int, int]],
    *,
    blocker_root: bool,
) -> None:
    token = os.environ.get("JIRA_TOKEN")
    if not token or not sizes or not re.fullmatch(r"[a-z0-9-]+\.atlassian\.net", site):
        return
    existing = _media_ids(_object(original.get("body")))
    if existing:
        if len(existing) != len(sizes):
            raise PreviewError()
        return
    if original.get("updated") != original.get("created") and (
        blocker_root or original.get("parentId")
    ):
        raise PreviewError()
    author = str(_object(original.get("author")).get("accountId"))
    try:
        email = await asyncio.to_thread(_identity, binary, site, author)
        async with httpx.AsyncClient(
            base_url=f"https://{site}/rest/api/3/", auth=(email, token), timeout=20
        ) as client:
            media = {key: Media(await media_id(client, key), *size) for key, size in sizes.items()}
            body = document(report, media, blocker_root=blocker_root)
            await replace_verified(client, issue, original, body)
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):
        raise PreviewError() from None
