"""Resolve Feishu source material before the Agent answers a referenced question."""

from __future__ import annotations

import asyncio
import json
import re
import subprocess
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parseaddr, parsedate_to_datetime
from html import unescape
from pathlib import Path
from typing import Literal, cast

from lumon.agents.agent.model import InboundMessage

_DOC_URL = re.compile(
    r"https://(?:[a-z0-9-]+\.)*(?:feishu\.cn|larksuite\.com|doubao\.com)"
    r"/(?:docx|wiki)/[a-z0-9]+(?=$|[\s?#)\]>.,\"'])",
    re.IGNORECASE,
)
_SOURCE_BLOCK = re.compile(
    r"<feishu-(quoted-message|card-context|shared-context)>\n(.*?)\n</feishu-\1>", re.DOTALL
)
_DOCUMENT_SHARE_LINK = re.compile(
    r"\[[^\]\n]*\]\((https://[^\s)]+)\)|<(https://[^\s>]+)>|(https://[^\s<>]+)",
    re.IGNORECASE,
)
_MAIL_SENDER = re.compile(
    r"^(?:sender|from|发件人|寄件人|發件人)\s*[:：]\s*(.+)$", re.IGNORECASE | re.MULTILINE
)
_MAIL_TIME = re.compile(r"^(?:time|date|时间|時間)\s*[:：]\s*(.+)$", re.IGNORECASE | re.MULTILINE)
_LOCAL_MAIL_DATE = re.compile(
    r"(\d{4}年\d{1,2}月\d{1,2}日)\s*"
    r"(?:[（(]\s*(?:周|週|星期)[一二三四五六日天]\s*[）)]\s*)?"
    r"(\d{1,2}:\d{2})(?=\s|$)"
)
_ENGLISH_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_ENGLISH_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_PARTIAL_MAIL_DATE = re.compile(
    rf"({'|'.join(_ENGLISH_WEEKDAYS)})\s*,\s*"
    rf"({'|'.join(_ENGLISH_MONTHS)})\s*,\s*((?:[01]\d|2[0-3]):[0-5]\d)(?=\s|$)",
    re.IGNORECASE,
)
_MAX_SOURCE_LENGTH = 40_000
_READ_TIMEOUT = 12
_LOOKUP_DENIED = "Full-source lookup is only available for messages from the signed-in Feishu user."

CliRead = Callable[..., Mapping[str, object]]
AsyncCliRead = Callable[..., Awaitable[Mapping[str, object]]]
AttachmentDownload = Callable[[str, int], bytes | None]


@dataclass(frozen=True, slots=True)
class ReferenceContext:
    text: str = ""
    images: tuple[Path, ...] = ()


@dataclass(frozen=True, slots=True)
class ChatAttachmentEvidence:
    kind: Literal["chat_file", "chat_image"]
    name: str
    path: Path | None = None

    def source_record(self) -> dict[str, object]:
        if self.path is None:
            return _unavailable(self.kind, self.name)
        return {
            "kind": self.kind,
            "reference": self.name,
            "status": "available",
            "local_path": str(self.path),
        }


@dataclass(frozen=True, slots=True)
class MailPreview:
    subject: str
    sender: str
    date: datetime | None
    partial_date: tuple[str, str, str] | None = None


def document_links(text: str) -> tuple[str, ...]:
    """Recognize Feishu document addresses and drop selection anchors and query strings."""

    return tuple(dict.fromkeys(match.group() for match in _DOC_URL.finditer(text)))


def is_document_share(text: str) -> bool:
    """Recognize a message that only shares Feishu documents."""

    def remove_document_link(match: re.Match[str]) -> str:
        url = next(url for url in match.groups() if url is not None)
        base = re.split(r"[?#]", url, maxsplit=1)[0]
        return "" if _DOC_URL.fullmatch(base) else match[0]

    return bool(text.strip()) and not _DOCUMENT_SHARE_LINK.sub(remove_document_link, text).strip()


def _references(text: str) -> tuple[tuple[MailPreview, ...], tuple[str, ...]]:
    previews: list[MailPreview] = []

    def keep_document_reference(match: re.Match[str]) -> str:
        preview = _mail_preview(match[2])
        if preview is None:
            return match[2]
        previews.append(preview)
        return ""

    document_text = _SOURCE_BLOCK.sub(keep_document_reference, text)
    return tuple(dict.fromkeys(previews)), document_links(document_text)


async def read_reference_context(
    message: InboundMessage,
    *,
    image_directory: Path,
    read: CliRead | None = None,
    download: AttachmentDownload | None = None,
    chat_attachments: tuple[ChatAttachmentEvidence, ...] = (),
) -> ReferenceContext:
    """Fetch the original sources without altering the stored inbound message."""

    del image_directory, download  # Kept for callers of the former attachment prefetch.
    sources = [attachment.source_record() for attachment in chat_attachments]
    previews, documents = _references(message.text)
    if not previews and not documents:
        return _render(sources) if sources else ReferenceContext()
    if message.sender_type != "user":
        return _render(sources, _LOOKUP_DENIED)

    async def read_source(*args: str) -> Mapping[str, object]:
        return await asyncio.to_thread(read or _read_cli, *args)

    try:
        async with asyncio.timeout(30):
            profile = await read_source("contact", "+get-user")
            if not _same_user(message, _object(profile.get("user"))):
                return _render(sources, _LOOKUP_DENIED)
            await _read_sources(previews, documents, read_source, sources)
    except TimeoutError:
        return _render(sources, "Full-source lookup timed out. Some sources may be missing.")
    return _render(sources)


async def _read_sources(
    previews: tuple[MailPreview, ...],
    documents: tuple[str, ...],
    read: AsyncCliRead,
    sources: list[dict[str, object]],
) -> None:
    seen_threads: set[str] = set()
    for preview in previews:
        thread = await _resolve_thread(preview, read)
        if thread is None:
            sources.append(_unavailable("email_thread", preview.subject))
            continue
        if thread[0] not in seen_threads:
            seen_threads.add(thread[0])
            sources.append(await _read_thread(preview.subject, *thread, read))
    for url in documents:
        result = await read("docs", "+fetch", "--doc", url, "--doc-format", "markdown")
        document = _object(result.get("document"))
        content = _string(document.get("content"))
        if not content or document.get("has_more") is True or result.get("has_more") is True:
            sources.append(_unavailable("document", url))
        else:
            sources.append(
                {"kind": "document", "reference": url, "status": "complete", "content": content}
            )


def _same_user(message: InboundMessage, identity: Mapping[str, object]) -> bool:
    if message.sender_id.startswith("ou_") and message.sender_id == identity.get("open_id"):
        return True
    union_id = message.sender_union_id
    return bool(union_id and union_id.startswith("on_") and union_id == identity.get("union_id"))


def _mail_preview(text: str) -> MailPreview | None:
    plain = unescape(text).replace("**", "").replace("__", "").strip()
    sender = _MAIL_SENDER.search(plain)
    date = _MAIL_TIME.search(plain)
    if sender is None or date is None or not plain:
        return None
    address = parseaddr(sender[1].replace("\u00ad", ""))[1].casefold()
    if not address or "@" not in address:
        return None
    local_date = _LOCAL_MAIL_DATE.match(plain, date.start(1))
    timestamp = f"{local_date[1]} {local_date[2]}" if local_date else date[1]
    subject = plain.splitlines()[0].lstrip("# ").strip()
    parsed_date = _date(timestamp)
    # Some Feishu cards omit the day and year from the API's rendered date.
    partial = _PARTIAL_MAIL_DATE.match(plain, date.start(1)) if parsed_date is None else None
    partial_date = (partial[1].casefold(), partial[2].casefold(), partial[3]) if partial else None
    return MailPreview(subject, address, parsed_date, partial_date)


def _date(value: str) -> datetime | None:
    value = value.strip()
    if re.fullmatch(r"[0-9]{10}(?:[0-9]{3})?", value):
        timestamp = int(value) / (1000 if len(value) == 13 else 1)
        return datetime.fromtimestamp(timestamp, UTC)
    if ":" not in value:
        return None
    if "年" in value:
        try:
            return datetime.strptime(value, "%Y年%m月%d日 %H:%M")
        except ValueError:
            return None
    try:
        return parsedate_to_datetime(value)
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        try:
            return datetime.strptime(value, "%a, %b %d, %Y, %H:%M")
        except ValueError:
            return None


def _minute(value: datetime) -> datetime:
    return value.replace(tzinfo=None, second=0, microsecond=0)


def _mail_matches(item: Mapping[str, object], preview: MailPreview) -> bool:
    if unescape(_string(item.get("subject"))).casefold() != preview.subject.casefold():
        return False
    if parseaddr(_string(item.get("from")))[1].casefold() != preview.sender:
        return False
    sent = _date(_string(item.get("date")))
    if sent is None:
        return False
    date = preview.date
    if date is None:
        local_time = sent.astimezone()
        return preview.partial_date == (
            _ENGLISH_WEEKDAYS[local_time.weekday()],
            _ENGLISH_MONTHS[local_time.month - 1],
            local_time.strftime("%H:%M"),
        )
    if _minute(sent) == _minute(date) and date.tzinfo is None:
        return True
    return _minute(sent.astimezone(date.tzinfo)) == _minute(date)


async def _resolve_thread(preview: MailPreview, read: AsyncCliRead) -> tuple[str, str] | None:
    if not preview.subject or (preview.date is None and preview.partial_date is None):
        return None
    filters = json.dumps({"subject": preview.subject, "from": [preview.sender]}, ensure_ascii=False)
    listing = await read("mail", "+triage", "--filter", filters, "--max", "100")
    if listing.get("has_more") is not False:
        return None
    matches = [item for item in _objects(listing.get("messages")) if _mail_matches(item, preview)]
    if len(matches) != 1:
        return None
    message_id = _string(matches[0].get("message_id"))
    if not message_id:
        return None
    thread_id = _string(matches[0].get("thread_id"))
    if thread_id:
        return thread_id, message_id
    mail = await read("mail", "+message", "--message-id=" + message_id, "--html=false")
    thread_id = _string(mail.get("thread_id"))
    return (thread_id, message_id) if thread_id else None


async def _read_thread(
    subject: str, thread_id: str, message_id: str, read: AsyncCliRead
) -> dict[str, object]:
    thread = await read("mail", "+thread", "--thread-id=" + thread_id, "--html=false")
    messages = _objects(thread.get("messages"))
    if (
        not messages
        or len(messages) != thread.get("message_count")
        or thread.get("has_more") is True
        or not any(item.get("message_id") == message_id for item in messages)
    ):
        return _unavailable("email_thread", subject)
    delivered = [
        item
        for item in messages
        if item.get("message_state_text") != "draft" and item.get("message_state") not in (3, "3")
    ]
    if not delivered:
        return _unavailable("email_thread", subject)
    message_bodies = _mail_bodies(delivered)
    complete = all("body_plain_text" in body for body in message_bodies)
    source: dict[str, object] = {
        "kind": "email_thread",
        "reference": subject,
        "status": "complete" if complete else "partial",
        "messages": message_bodies,
    }
    if not complete:
        source["reason"] = "One or more messages did not include a readable body."
    return source


def _mail_attachments(message: Mapping[str, object]) -> list[dict[str, object]]:
    message_id = _string(message.get("message_id"))
    attachments: list[dict[str, object]] = []
    for item in _objects(message.get("attachments")):
        size = item.get("size")
        attachments.append(
            {
                "message_id": message_id,
                "attachment_id": _string(item.get("id")),
                "filename": _string(item.get("filename")) or "Unnamed attachment",
                "content_type": _string(item.get("content_type")),
                "size": size if type(size) is int else None,
                "inline": item.get("is_inline") is True,
                "status": "not_preloaded",
            }
        )
    return attachments


def _mail_bodies(messages: list[Mapping[str, object]]) -> list[dict[str, object]]:
    records: list[dict[str, object]] = []
    earlier_bodies: list[tuple[int, str]] = []
    for number, message in enumerate(messages, start=1):
        record = _mail_body(message)
        records.append(record)
        body = record.get("body_plain_text")
        if not isinstance(body, str) or len(body) < 512:
            continue
        # An exact suffix can be restored from the earlier message without sending it twice.
        for prior_number, prior_body in reversed(earlier_bodies):
            if body.endswith(prior_body):
                record["body_plain_text"] = body[: -len(prior_body)]
                record["quoted_suffix_from_message"] = prior_number
                break
        earlier_bodies.append((number, body))
    return records


def _mail_body(message: Mapping[str, object]) -> dict[str, object]:
    evidence = {
        key: message[key]
        for key in ("subject", "head_from", "to", "cc", "date", "date_formatted")
        if key in message
    }
    body = message.get("body_plain_text")
    if isinstance(body, str) and (body.strip() or not message.get("body_preview")):
        evidence["body_plain_text"] = body
    else:
        evidence["body_status"] = "unavailable"
    attachments = _mail_attachments(message)
    if attachments:
        evidence["attachments"] = attachments
    return evidence


def _read_cli(*args: str) -> Mapping[str, object]:
    try:
        result = subprocess.run(
            ["lark-cli", *args, "--as", "user", "--format", "json"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_READ_TIMEOUT,
        )
        payload = _object(json.loads(result.stdout))
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if payload.get("ok") is True and payload.get("identity") == "user":
        return _object(payload.get("data"))
    # Mail triage prints a plain JSON list envelope even with explicit --as user.
    if args[:2] == ("mail", "+triage") and isinstance(payload.get("has_more"), bool):
        return payload
    return {}


def _render(sources: list[dict[str, object]], issue: str = "") -> ReferenceContext:
    records: list[dict[str, object]] = []
    used = 0
    for source in sources:
        size = len(json.dumps(source, ensure_ascii=False).replace("<", "\\u003c"))
        if used + size > _MAX_SOURCE_LENGTH:
            record = {
                key: value for key, value in source.items() if key not in {"content", "messages"}
            }
            record.update(status="unavailable", reason="Source exceeds the context limit.")
            records.append(record)
            continue
        records.append(source)
        used += size
    content = json.dumps({"sources": records, "issue": issue}, ensure_ascii=False)
    text = (
        "<feishu-reference-context>\n"
        + content.replace("<", "\\u003c")
        + "\n</feishu-reference-context>"
    )
    return ReferenceContext(text=text)


def _unavailable(kind: str, reference: str) -> dict[str, object]:
    return {"kind": kind, "reference": reference, "status": "unavailable"}


def _object(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value)
    return {}


def _objects(value: object) -> tuple[Mapping[str, object], ...]:
    if isinstance(value, list):
        return tuple(_object(item) for item in cast(list[object], value))
    return ()


def _string(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""
