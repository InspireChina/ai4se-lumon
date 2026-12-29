"""Upgrade a verified TWG reply in place. Never create a second comment here."""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from uuid import UUID

import httpx
from pydantic import BaseModel

from lumon.auto_test.jira_report import Badge, Report, ResultText, previews
from lumon.auto_test.model import Artifact, TestRun
from lumon.auto_test.process import command
from lumon.errors import PreflightError
from lumon.tools.twg_jira import resolve_twg_binary

type Node = dict[str, object]

_SCREENSHOT_MAX_WIDTH = 480
_SCREENSHOT_MAX_HEIGHT = 400
_BADGE_COLORS = {Badge.PASSED: "#216E4E", Badge.FAILED: "#AE2E24", Badge.MANUAL: "#A54800"}


async def prepare_recording(run: TestRun, evidence: Path) -> TestRun:
    """Convert only recordings selected for Jira, one at a time."""
    conversions: dict[str, Artifact] = {}
    for video in previews(run):
        if video.kind == "video" and video.filename.endswith(".webm"):
            converted = await _encode_webm(video, evidence)
            if converted:
                conversions[video.filename] = converted
    if not conversions:
        return run
    results = list(run.results)
    for index, case in enumerate(results):
        if not any(file.filename in conversions for file in case.artifacts):
            continue
        artifacts = tuple(conversions.get(item.filename, item) for item in case.artifacts)
        observations = tuple(
            item.model_copy(update={"recording": conversions[item.recording].filename})
            if item.recording and item.recording in conversions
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
    def __init__(self, detail: str = "Jira could not confirm inline evidence.") -> None:
        super().__init__(f"{detail} Check the existing comment and retry Jira publication.")


def _preview_token(site: str, email: str) -> str:
    """LaunchAgents do not inherit the interactive shell's Jira credentials."""
    if token := os.environ.get("JIRA_TOKEN", "").strip():
        return token
    if sys.platform == "darwin":
        lookup = subprocess.run(
            [
                "/usr/bin/security",
                "find-generic-password",
                "-s",
                f"com.lumon.jira-media.{site}",
                "-a",
                email,
                "-w",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
        )
        if lookup.returncode == 0 and (token := lookup.stdout.decode().strip()):
            return token
    raise PreviewError("Jira inline evidence needs an API token for the comment author.")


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

    def block(self, caption: str, *, screenshot: bool) -> Node:
        layout: Node = {"layout": "center"}
        if screenshot:
            # Jira sizes the container by width. Keep the original media dimensions for its ratio.
            width_at_max_height = self.width * _SCREENSHOT_MAX_HEIGHT // self.height
            width = min(self.width, _SCREENSHOT_MAX_WIDTH, width_at_max_height)
            layout.update(width=max(1, width), widthType="pixel")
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
            "attrs": layout,
            "content": [{"type": "media", "attrs": attrs}],
        }


def _text(text: str, *marks: Node) -> Node:
    node: Node = {"type": "text", "text": text}
    if marks:
        node["marks"] = list(marks)
    return node


def _color(badge: Badge) -> Node:
    return {"type": "textColor", "attrs": {"color": _BADGE_COLORS[badge]}}


def _result_nodes(*items: ResultText) -> list[Node]:
    # Jira coalesces adjacent plain text. Emit the same boundaries for read-back verification.
    nodes: list[Node] = []
    plain = ""
    for index, item in enumerate(items):
        if index:
            plain += " · "
        if item.badge:
            if plain:
                nodes.append(_text(plain))
            nodes.append(_text(f"{item.badge} {item.label}", _color(item.badge)))
            plain = ""
        else:
            plain += item.label
        plain += item.suffix
    if plain:
        nodes.append(_text(plain))
    return nodes


def _label(label: str, report: Report) -> Node:
    if label == report.manual_label:
        return _text(label, {"type": "strong"}, _color(Badge.MANUAL))
    return _text(label, {"type": "strong"})


def _paragraph(*content: Node) -> Node:
    return {"type": "paragraph", "content": list(content)}


def document(report: Report, media: dict[str, Media], *, blocker_root: bool) -> Node:
    content: list[Node] = [
        {"type": "heading", "attrs": {"level": 3}, "content": [_text(report.title)]}
    ]
    if report.counts:
        content.append(_paragraph(*_result_nodes(*report.counts)))
    if report.finding:
        content.append(_paragraph(_text(report.finding)))
    for label, text in report.lines:
        content.append(_paragraph(_label(label, report), _text("  " + text)))
    for case in report.cases:
        content.append(
            {"type": "heading", "attrs": {"level": 4}, "content": _result_nodes(case.heading)}
        )
        if case.meta:
            content.append(_paragraph(_text(case.meta)))
        for label, value in case.fields:
            content.append(_paragraph(_text(label, {"type": "strong"}), _text("  " + value)))
        if case.steps:
            content.append(_paragraph(_text(report.steps_label, {"type": "strong"})))
            step_items = [
                {"type": "listItem", "content": [_paragraph(_text(step))]} for step in case.steps
            ]
            content.append({"type": "orderedList", "content": step_items})
        for label, value in case.outcome_fields:
            content.append(_paragraph(_text(label, {"type": "strong"}), _text("  " + value)))
        if case.records:
            content.append(_paragraph(_text(report.backend_evidence_label, {"type": "strong"})))
            record_items = [
                {"type": "listItem", "content": [_paragraph(_text(rec))]} for rec in case.records
            ]
            content.append({"type": "bulletList", "content": record_items})
    for section in report.sections:
        content.append(_paragraph(_label(section.heading, report)))
        if section.note:
            content.append(_paragraph(_text(section.note)))
        items = [
            {"type": "listItem", "content": [_paragraph(*_result_nodes(item))]}
            for item in section.items
        ]
        content.append({"type": "bulletList", "content": items})
    for caption, url in report.links:
        link = _text(caption, {"type": "link", "attrs": {"href": url}})
        # Keep the attachment link next to its preview in case and step order.
        content.append(_paragraph(link))
        attachment_id = url.rsplit("/", 1)[-1]
        preview = media.get(attachment_id)
        if preview:
            content.append(
                preview.block(caption, screenshot=attachment_id in report.screenshot_ids)
            )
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
    if not sizes and (
        not any(count.badge for count in report.counts)
        or original.get("updated") != original.get("created")
    ):
        return
    if not re.fullmatch(r"[a-z0-9-]+\.atlassian\.net", site):
        raise PreviewError()
    existing = _media_ids(_object(original.get("body")))
    author = str(_object(original.get("author")).get("accountId"))
    try:
        email = await asyncio.to_thread(_identity, binary, site, author)
        token = await asyncio.to_thread(_preview_token, site, email)
        async with httpx.AsyncClient(
            base_url=f"https://{site}/rest/api/3/", auth=(email, token), timeout=20
        ) as client:
            media = {key: Media(await media_id(client, key), *size) for key, size in sizes.items()}
            body = document(report, media, blocker_root=blocker_root)
            expected = _media_ids(body)
            if len(expected) != len(sizes) or (existing and existing != expected):
                raise PreviewError()
            if existing:
                return
            if original.get("updated") != original.get("created") and (
                blocker_root or original.get("parentId")
            ):
                raise PreviewError()
            await replace_verified(client, issue, original, body)
    except (
        httpx.HTTPError,
        httpx.InvalidURL,
        OSError,
        ValueError,
        subprocess.SubprocessError,
    ):
        raise PreviewError() from None
