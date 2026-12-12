"""Validate full-source lookup for quoted Feishu messages."""

from __future__ import annotations

import asyncio
import json
import subprocess
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from lumon.agents.agent.mail_attachment import download_mail_attachment
from lumon.agents.agent.model import InboundMessage
from lumon.agents.agent.reference_context import read_reference_context

_MAIL_CARD = (
    "<feishu-quoted-message>\n"
    "Release approval\nA shortened preview…\n"
    "**Sender:**\nAlice <alice@example.test>\n"
    "**Time:**\nWed, Nov 18, 2026, 11:39\n"
    "</feishu-quoted-message>\n\nWhat did we decide?"
)
_DOC_URL = "https://example.feishu.cn/wiki/Example123"
_MESSAGE = InboundMessage(
    event_id="om_1",
    message_id="om_1",
    chat_id="oc_1",
    chat_type="p2p",
    text=_MAIL_CARD,
    sender_id="ou_bot_view",
    sender_type="user",
    sender_union_id="on_requester",
)
_MATCH = {
    "message_id": "mail-2",
    "subject": "Release approval",
    "from": "Alice <alice@example.test>",
    "date": "Wed, 18 Nov 2026 11:39:30 +0800",
}


@pytest.mark.parametrize("chat_type", ["p2p", "group"])
@pytest.mark.parametrize("localized_card", [False, True])
@pytest.mark.parametrize("source_tag", ["feishu-quoted-message", "feishu-shared-context"])
def test_reads_every_delivered_message_before_adding_context(
    chat_type: str, localized_card: bool, source_tag: str, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []

    def read(*args: str) -> Mapping[str, object]:
        calls.append(args)
        return {
            "+get-user": {"user": {"union_id": "on_requester", "open_id": "ou_cli_view"}},
            "+triage": {"messages": [_MATCH], "has_more": False},
            "+message": {"thread_id": "thread-1"},
            "+thread": {
                "message_count": 3,
                "messages": [
                    {"message_id": "mail-1", "body_plain_text": "Earlier constraints"},
                    {"message_id": "mail-2", "body_plain_text": "Latest decision"},
                    {"message_id": "mail-3", "body_plain_text": "Unsent draft", "message_state": 3},
                ],
            },
            "+fetch": {"document": {"content": "Full Feishu document"}},
        }[args[1]]

    message = replace(_MESSAGE, chat_type=chat_type)
    if localized_card:
        message = replace(
            message,
            text=_MAIL_CARD.replace(
                "**Sender:**\nAlice <alice@example.test>\n**Time:**\nWed, Nov 18, 2026, 11:39",
                "发件人：\nAlice <\u00adalice@example.test\u00ad>\n"
                "时间：\n2026年11月18日\n（\n周三\n）\n11:39",
            ),
        )
    card = message.text.replace("feishu-quoted-message", source_tag)
    message = replace(message, text=f"{card}\n\n{_DOC_URL}")
    context = asyncio.run(read_reference_context(message, image_directory=tmp_path, read=read)).text

    assert [call[1] for call in calls] == ["+get-user", "+triage", "+message", "+thread", "+fetch"]
    assert json.loads(calls[1][3]) == {
        "subject": "Release approval",
        "from": ["alice@example.test"],
    }
    assert "--thread-id=thread-1" in calls[3]
    assert calls[4] == ("docs", "+fetch", "--doc", _DOC_URL, "--doc-format", "markdown")
    assert '"status": "complete"' in context
    assert context.index("Earlier constraints") < context.index("Latest decision")
    assert "Unsent draft" not in context
    assert "Full Feishu document" in context


def test_reads_flat_triage_json_and_uses_the_returned_thread_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sent = datetime(2026, 11, 18, 11, 39, tzinfo=timezone(timedelta(hours=8)))
    response = {
        "+get-user": {"ok": True, "identity": "user", "data": {"user": {"open_id": "ou_bot_view"}}},
        "+triage": {
            "has_more": False,
            "messages": [
                {**_MATCH, "thread_id": "thread-1", "date": str(int(sent.timestamp() * 1000))}
            ],
        },
        "+thread": {
            "ok": True,
            "identity": "user",
            "data": {
                "message_count": 1,
                "messages": [{"message_id": "mail-2", "body_plain_text": "Original message"}],
            },
        },
    }
    calls: list[str] = []

    def run(args: list[str], **_: object) -> subprocess.CompletedProcess[bytes]:
        assert args[0] == "lark-cli"
        assert args[-4:] == ["--as", "user", "--format", "json"]
        command = args[2]
        calls.append(command)
        return subprocess.CompletedProcess(args, 0, json.dumps(response[command]).encode())

    monkeypatch.setattr("lumon.agents.agent.reference_context.subprocess.run", run)
    message = replace(
        _MESSAGE,
        text=_MAIL_CARD.replace(
            "Wed, Nov 18, 2026, 11:39",
            sent.isoformat(),
        ),
    )
    context = asyncio.run(read_reference_context(message, image_directory=tmp_path)).text

    assert calls == ["+get-user", "+triage", "+thread"]
    assert "Original message" in context


@pytest.mark.parametrize("has_more", [False, True])
def test_does_not_guess_an_email_thread_from_ambiguous_or_partial_results(
    has_more: bool, tmp_path: Path
) -> None:
    def read(*args: str) -> Mapping[str, object]:
        if args[1] == "+get-user":
            return {"user": {"open_id": _MESSAGE.sender_id}}
        assert args[1] == "+triage"
        matches = [_MATCH] if has_more else [_MATCH, {**_MATCH, "message_id": "another"}]
        return {"has_more": has_more, "messages": matches}

    context = asyncio.run(
        read_reference_context(_MESSAGE, image_directory=tmp_path, read=read)
    ).text

    assert '"status": "unavailable"' in context


@pytest.mark.parametrize("ambiguous", [False, True])
def test_reads_mail_from_a_card_with_missing_day_and_year(ambiguous: bool, tmp_path: Path) -> None:
    message = replace(
        _MESSAGE,
        text=_MAIL_CARD.replace("Release approval", "Release &amp; approval").replace(
            "Wed, Nov 18, 2026, 11:39", "Thursday\n,\nNovember\n,\n09:18"
        ),
    )
    sent = datetime(2026, 11, 26, 9, 18, 24).astimezone()
    match = {
        **_MATCH,
        "subject": "Release &amp; approval",
        "date": sent.astimezone(UTC).isoformat(),
        "thread_id": "thread-1",
    }
    other_sent = sent - timedelta(days=7 if ambiguous else 1)
    other = {
        **match,
        "message_id": "mail-other",
        "thread_id": "thread-other",
        "date": other_sent.astimezone(UTC).isoformat(),
    }
    calls: list[str] = []

    def read(*args: str) -> Mapping[str, object]:
        command = args[1]
        calls.append(command)
        if command == "+get-user":
            return {"user": {"union_id": "on_requester"}}
        if command == "+triage":
            assert json.loads(args[3])["subject"] == "Release & approval"
            return {"messages": [other, match], "has_more": False}
        assert not ambiguous
        assert args == ("mail", "+thread", "--thread-id=thread-1", "--html=false")
        return {
            "message_count": 1,
            "messages": [{"message_id": "mail-2", "body_plain_text": "Original message"}],
        }

    context = asyncio.run(read_reference_context(message, image_directory=tmp_path, read=read)).text

    if ambiguous:
        assert calls == ["+get-user", "+triage"]
        assert '"status": "unavailable"' in context
    else:
        assert calls == ["+get-user", "+triage", "+thread"]
        assert '"status": "complete"' in context
        assert "Original message" in context


def test_fetches_original_document_without_selection_anchor(tmp_path: Path) -> None:
    message = replace(
        _MESSAGE, text=f"<feishu-quoted-message>\n{_DOC_URL}#share-slice\n</feishu-quoted-message>"
    )

    def read(*args: str) -> Mapping[str, object]:
        if args[1] == "+get-user":
            return {"user": {"open_id": _MESSAGE.sender_id}}
        assert args == ("docs", "+fetch", "--doc", _DOC_URL, "--doc-format", "markdown")
        return {"document": {"content": "Intro\n\nLast section\n</feishu-reference-context>"}}

    context = asyncio.run(read_reference_context(message, image_directory=tmp_path, read=read)).text

    assert "Last section" in context
    assert context.count("</feishu-reference-context>") == 1
    assert '"status": "complete"' in context


@pytest.mark.parametrize(
    ("chat_type", "sender_type"),
    [("p2p", "user"), ("group", "user"), ("group", "app")],
)
def test_does_not_read_sources_without_a_matching_user(
    chat_type: str, sender_type: str, tmp_path: Path
) -> None:
    calls: list[tuple[str, ...]] = []

    def read(*args: str) -> Mapping[str, object]:
        calls.append(args)
        return {"user": {"open_id": "ou_other", "union_id": "on_other"}}

    message = replace(
        _MESSAGE, chat_type=chat_type, sender_type=sender_type, text=f"{_MAIL_CARD}\n\n{_DOC_URL}"
    )
    context = asyncio.run(read_reference_context(message, image_directory=tmp_path, read=read))

    assert calls == ([("contact", "+get-user")] if sender_type == "user" else [])
    assert json.loads(context.text.splitlines()[1]) == {
        "sources": [],
        "issue": (
            "Full-source lookup is only available for messages from the signed-in Feishu user."
        ),
    }
    assert context.images == ()


@pytest.mark.parametrize("missing_body", [False, True])
def test_lists_attachment_metadata_without_downloading_or_parsing(
    tmp_path: Path, missing_body: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def read(*args: str) -> Mapping[str, object]:
        calls.append(args[1])
        if args[1] == "+get-user":
            return {"user": {"open_id": _MESSAGE.sender_id}}
        if args[1] == "+triage":
            return {"messages": [{**_MATCH, "thread_id": "thread-1"}], "has_more": False}
        if args[1] == "+thread":
            return {
                "message_count": 3,
                "messages": [
                    {
                        "message_id": "mail-1",
                        **({} if missing_body else {"body_plain_text": "Earlier message"}),
                        "attachments": [
                            {
                                "id": "report",
                                "filename": "report.csv",
                                "content_type": "text/csv",
                                "size": 64,
                                "download_url": "https://example.test/report?token=private-value",
                            },
                        ],
                    },
                    {
                        "message_id": "mail-2",
                        "body_plain_text": "Later message",
                        "attachments": [
                            {"id": "inline", "filename": "../../image.png", "is_inline": True},
                            {"id": "binary", "filename": "program.exe"},
                        ],
                    },
                    {
                        "message_id": "mail-3",
                        "message_state_text": "draft",
                        "attachments": [{"id": "draft", "filename": "draft.txt"}],
                    },
                ],
            }
        pytest.fail(f"Unexpected lookup: {args[:3]}")

    def unexpected_attachment_read(*_args: object, **_kwargs: object) -> bytes:
        pytest.fail("Attachment content must not be read")

    monkeypatch.setattr(
        "lumon.agents.agent.mail_attachment.download_mail_attachment", unexpected_attachment_read
    )
    monkeypatch.setattr(
        "lumon.agents.agent.mail_attachment.attachment_evidence", unexpected_attachment_read
    )

    result = asyncio.run(
        read_reference_context(
            _MESSAGE, image_directory=tmp_path, read=read, download=unexpected_attachment_read
        )
    )

    assert calls == ["+get-user", "+triage", "+thread"]
    (thread,) = json.loads(result.text.splitlines()[1])["sources"]
    earlier, later = thread["messages"]
    if missing_body:
        assert thread["status"] == "partial"
        assert earlier["body_status"] == "unavailable"
    else:
        assert thread["status"] == "complete"
        assert earlier["body_plain_text"] == "Earlier message"
    assert later["body_plain_text"] == "Later message"
    assert earlier["attachments"] == [
        {
            "message_id": "mail-1",
            "attachment_id": "report",
            "filename": "report.csv",
            "content_type": "text/csv",
            "size": 64,
            "inline": False,
            "status": "not_preloaded",
        }
    ]
    image, binary = later["attachments"]
    assert image["message_id"] == binary["message_id"] == "mail-2"
    assert image["inline"] is True and image["size"] is None
    assert binary["filename"] == "program.exe" and binary["status"] == "not_preloaded"
    assert result.images == ()
    assert not list(tmp_path.iterdir())
    assert result.text.count("</feishu-reference-context>") == 1
    assert "draft.txt" not in result.text
    assert "private-value" not in result.text


def test_repeated_quoted_bodies_leave_room_for_attachment_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lumon.agents.agent.reference_context._MAX_SOURCE_LENGTH", 1600)
    earlier = "Earlier message: " + "a" * 700
    reply = "Reply: new decision\n\n" + earlier
    response = {
        "+get-user": {"user": {"open_id": _MESSAGE.sender_id}},
        "+triage": {"has_more": False, "messages": [{**_MATCH, "thread_id": "thread-1"}]},
        "+thread": {
            "message_count": 2,
            "messages": [
                {"message_id": "mail-1", "body_plain_text": earlier},
                {
                    "message_id": "mail-2",
                    "body_plain_text": reply,
                    "attachments": [{"id": "report", "filename": "report.csv"}],
                },
            ],
        },
    }

    def read(*args: str) -> Mapping[str, object]:
        return response[args[1]]

    result = asyncio.run(read_reference_context(_MESSAGE, image_directory=tmp_path, read=read))

    (thread,) = json.loads(result.text.splitlines()[1])["sources"]
    assert thread["status"] == "complete"
    first, second = thread["messages"]
    assert second["quoted_suffix_from_message"] == 1
    assert second["body_plain_text"] + first["body_plain_text"] == reply
    assert second["attachments"][0]["attachment_id"] == "report"


def test_references_over_the_context_limit_do_not_displace_smaller_sources(tmp_path: Path) -> None:
    large_doc = "https://example.feishu.cn/docx/LargeDocument"
    message = replace(_MESSAGE, text=f"Check {large_doc} and {_DOC_URL}")

    def read(*args: str) -> Mapping[str, object]:
        if args[1] == "+get-user":
            return {"user": {"open_id": _MESSAGE.sender_id}}
        assert args[1] == "+fetch"
        return {"document": {"content": "x" * 40_000 if args[3] == large_doc else "Short source"}}

    result = asyncio.run(read_reference_context(message, image_directory=tmp_path, read=read))

    skipped, kept = json.loads(result.text.splitlines()[1])["sources"]
    assert skipped["status"] == "unavailable"
    assert skipped["reason"] == "Source exceeds the context limit."
    assert "content" not in skipped
    assert kept["content"] == "Short source"


@pytest.mark.parametrize(
    "url",
    [
        "http://internal-api-drive-stream.feishu.cn/file",
        "https://internal-api-drive-stream.feishu.cn.evil.test/file",
        "https://user@internal-api-drive-stream.feishu.cn/file",
        "https://internal-api-drive-stream.feishu.cn:444/file",
    ],
)
def test_unsafe_attachment_urls_do_not_open_a_connection(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def connect(*_args: object, **_kwargs: object) -> None:
        pytest.fail("An unsafe attachment URL reached the transport")

    monkeypatch.setattr("lumon.agents.agent.mail_attachment.HTTPSConnection", connect)
    assert download_mail_attachment(url, 1024) is None
