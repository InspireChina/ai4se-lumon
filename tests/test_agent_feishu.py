"""Tests for Feishu message normalization and admission policy."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import lumon.agents.agent.feishu as feishu_module
from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.feishu import (
    AgentFeishuChannel,
    normalize_message,
    normalize_recalled_message,
)
from lumon.agents.agent.model import InboundFile, InboundImage, InboundMessage, RecalledMessage
from lumon.agents.agent.session_store import AgentSessionStore
from lumon.errors import AgentRuntimeError


def _raw(
    chat_type: str,
    text: str,
    sender_type: str = "user",
    mentioned_bot: bool = False,
    thread_id: str | None = "thread-1",
) -> dict[str, object]:
    return {
        "id": "om_1",
        "chat_id": "oc_1",
        "chat_type": chat_type,
        "body_text": text,
        "sender_id": "ou_1",
        "sender_type": sender_type,
        "mentioned_bot": mentioned_bot,
        "conversation": {"chat_id": "oc_1", "chat_type": chat_type, "thread_id": thread_id},
    }


def test_private_message_is_admitted() -> None:
    message = normalize_message(_raw("p2p", "hello"))

    assert message is not None
    assert message.admitted
    assert message.conversation_key == "oc_1"


def test_image_resources_are_normalized_without_persisting_opaque_keys() -> None:
    message = normalize_message(
        {
            **_raw("p2p", "Review this ![image](img-1)"),
            "resources": [
                {"type": "image", "file_key": "img-1", "file_name": "screen.png"},
                {"type": "image", "file_key": "img-1"},
                {"type": "file", "file_key": "file-1"},
            ],
        }
    )

    assert message is not None
    assert message.text == "Review this [image attachment]"
    assert message.user_text == "Review this"
    assert not message.should_defer
    assert message.images == (InboundImage(file_key="img-1", file_name="screen.png"),)
    assert message.files == (InboundFile(file_key="file-1"),)


@pytest.mark.parametrize(
    ("message_type", "body", "resources"),
    [
        ("image", "![image](img-1)", [{"type": "image", "file_key": "img-1"}]),
        ("post", "![Screenshot](img-1)", [{"type": "image", "file_key": "img-1"}]),
        (
            "file",
            '<file key="file-1" name="report.pdf"/>',
            [{"type": "file", "file_key": "file-1", "file_name": "report.pdf"}],
        ),
        ("text", "https://example.feishu.cn/docx/Example123#section", []),
        ("post", "[Launch checklist](https://example.feishu.cn/wiki/Example123)", []),
    ],
)
def test_standalone_attachment_and_document_shares_have_no_request_text(
    message_type: str, body: str, resources: list[dict[str, str]]
) -> None:
    message = normalize_message(
        {**_raw("p2p", body), "raw_content_type": message_type, "resources": resources}
    )

    assert message is not None and message.should_defer
    assert message.user_text == ""
    assert "img-1" not in message.text and "file-1" not in message.text


def test_document_link_with_user_text_is_a_request() -> None:
    text = "Check https://example.feishu.cn/docx/Example123"
    message = normalize_message({**_raw("p2p", text), "raw_content_type": "text"})

    assert message is not None and not message.should_defer
    assert message.user_text == text


def test_reply_without_new_text_is_admitted_for_quoted_context() -> None:
    message = normalize_message(
        {
            **_raw("p2p", ""),
            "reply": {"message_id": "om-parent"},
        }
    )

    assert message is not None
    assert message.text == ""
    assert message.should_defer


def test_group_thread_is_the_session_boundary() -> None:
    first = normalize_message(_raw("group", "@Agent first", mentioned_bot=True))
    second = normalize_message(
        {
            **_raw("group", "@Agent second", mentioned_bot=True),
            "id": "om_2",
            "conversation": {
                "chat_id": "oc_1",
                "chat_type": "group",
                "thread_id": "thread-1",
            },
        }
    )
    other_thread = normalize_message(
        {
            **_raw("group", "@Agent other", mentioned_bot=True),
            "id": "om_3",
            "conversation": {
                "chat_id": "oc_1",
                "chat_type": "group",
                "thread_id": "thread-2",
            },
        }
    )

    assert first is not None and second is not None and other_thread is not None
    assert first.conversation_key == second.conversation_key
    assert first.conversation_key != other_thread.conversation_key


def test_group_message_requires_bot_mention() -> None:
    ignored = normalize_message(_raw("group", "hello everyone"))
    admitted = normalize_message(_raw("group", "inspect the README", mentioned_bot=True))

    assert ignored is not None and not ignored.admitted
    assert admitted is not None and admitted.admitted and admitted.mentioned_agent


def test_bot_messages_are_ignored() -> None:
    message = normalize_message(_raw("p2p", "hello", sender_type="bot"))

    assert message is not None and not message.admitted


def test_recalled_message_is_normalized_from_raw_event() -> None:
    message = normalize_recalled_message(
        {
            "header": {"event_id": "recall-event"},
            "event": {"message_id": "om-1", "chat_id": "oc-1"},
        }
    )

    assert message == RecalledMessage(
        event_id="recall-event",
        message_id="om-1",
        chat_id="oc-1",
    )


class _FakePolicy:
    def __init__(self, **kwargs: object) -> None:
        self.values = kwargs


class _FakeInbound:
    def __init__(self, **kwargs: object) -> None:
        self.values = kwargs


class _FakeSdkChannel:
    instance: _FakeSdkChannel | None = None

    def __init__(self, **kwargs: object) -> None:
        self.values = kwargs
        self.handlers: dict[str, Any] = {}
        self.raw_handlers: dict[str, Any] = {}
        self.sent: list[tuple[str, object, object]] = []
        self.reactions: list[tuple[str, str]] = []
        self.reaction_success = True
        self.quoted_messages: dict[str, object] = {}
        self.downloaded_message_ids: list[str] = []
        self.downloaded_file_names: list[str | None] = []
        self.downloaded_resource_types: list[str] = []
        _FakeSdkChannel.instance = self

    def on(self, event: str, handler: Any) -> None:
        self.handlers[event] = handler

    def on_raw_event(self, event: str, handler: Any) -> None:
        self.raw_handlers[event] = handler

    async def start_background(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id: str, body: object, options: object) -> SimpleNamespace:
        self.sent.append((chat_id, body, options))
        return SimpleNamespace(success=True)

    async def add_reaction(self, message_id: str, emoji_type: str) -> SimpleNamespace:
        self.reactions.append((message_id, emoji_type))
        return SimpleNamespace(success=self.reaction_success)

    async def fetch_inbound_message(self, message_id: str) -> object | None:
        return self.quoted_messages.get(message_id)

    async def download_resource_to_file(
        self,
        file_key: str,
        *,
        resource_type: str,
        message_id: str,
        dest_dir: Path,
        file_name: str | None,
    ) -> Path:
        self.downloaded_resource_types.append(resource_type)
        self.downloaded_message_ids.append(message_id)
        self.downloaded_file_names.append(file_name)
        path = dest_dir / (f"{file_key}.png" if resource_type == "image" else f"{file_key}.pdf")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"image")
        return path


def test_got_it_reacts_to_the_original_message(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = AgentFeishuChannel(AgentConfig())
    sdk_channel = _FakeSdkChannel()
    monkeypatch.setattr(channel, "_channel", sdk_channel)

    asyncio.run(channel.add_got_it("om-followup"))

    assert sdk_channel.reactions == [("om-followup", "Get")]
    assert sdk_channel.sent == []


def test_direct_history_pages_skip_non_user_and_recalled_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sdk_channel = _FakeSdkChannel()
    channel = AgentFeishuChannel(AgentConfig())
    monkeypatch.setattr(channel, "_channel", sdk_channel)
    seen_pages: list[str | None] = []

    def item(message_id: str, **fields: object) -> SimpleNamespace:
        return SimpleNamespace(
            **{
                "message_id": message_id,
                "chat_id": "oc_1",
                "deleted": False,
                "create_time": "12340",
                "sender": SimpleNamespace(sender_type="user"),
                **fields,
            }
        )

    async def list_history(request: Any) -> SimpleNamespace:
        assert request.container_id_type == "chat"
        assert request.container_id == "oc_1"
        assert request.sort_type == "ByCreateTimeAsc"
        assert (request.start_time, request.end_time) == ("12", "13")
        seen_pages.append(request.page_token)
        if request.page_token is None:
            page = SimpleNamespace(
                has_more=True,
                page_token="next",
                items=[
                    item("om_1"),
                    item("recalled", deleted=True),
                    item("bot", sender=SimpleNamespace(sender_type="app")),
                    item("other", chat_id="oc_other"),
                    item("newer", create_time="12401"),
                ],
            )
        else:
            assert request.page_token == "next"
            page = SimpleNamespace(has_more=False, items=[item("om_2", create_time=12341)])
        return SimpleNamespace(success=lambda: True, data=page)

    client = SimpleNamespace(
        im=SimpleNamespace(v1=SimpleNamespace(message=SimpleNamespace(alist=list_history)))
    )
    monkeypatch.setattr(sdk_channel, "client", client, raising=False)
    sdk_channel.quoted_messages["om_1"] = _raw("unknown", "offline request")

    async def run() -> None:
        recovered_ids = [
            message_id
            async for message_id in channel.direct_history_ids("oc_1", start_ms=12300, end_ms=12400)
        ]
        assert recovered_ids == ["om_1", "om_2"]
        recovered = await channel.fetch_direct_history_message("oc_1", "om_1")
        assert recovered is not None
        assert recovered.admitted and not recovered.is_group
        assert recovered.text == "offline request"
        assert await channel.fetch_direct_history_message("oc_other", "om_1") is None

    asyncio.run(run())
    assert seen_pages == [None, "next"]


def test_got_it_reaction_reports_sdk_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    channel = AgentFeishuChannel(AgentConfig())
    sdk_channel = _FakeSdkChannel()
    sdk_channel.reaction_success = False
    monkeypatch.setattr(channel, "_channel", sdk_channel)

    with pytest.raises(AgentRuntimeError, match="acknowledgment reaction failed"):
        asyncio.run(channel.add_got_it("om-followup"))


def test_channel_explicitly_configures_message_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )

    async def run() -> None:
        async def handler(_message: InboundMessage) -> None:
            return None

        await channel.connect(handler)
        await channel.disconnect()

    asyncio.run(run())

    sdk_channel = _FakeSdkChannel.instance
    assert sdk_channel is not None
    policy = sdk_channel.values["policy"]
    inbound = sdk_channel.values["inbound"]
    assert isinstance(policy, _FakePolicy)
    assert isinstance(inbound, _FakeInbound)
    assert policy.values == {
        "dm_policy": "open",
        "group_policy": "open",
        "require_mention": True,
    }
    assert inbound.values == {
        "drop_self_sent": True,
        "expand_merge_forward": True,
        "fetch_interactive_card": True,
        "include_raw": True,
    }


def test_interactive_email_card_keeps_v1_body_and_quoted_history() -> None:
    message = normalize_message(
        {
            **_raw("p2p", "[interactive]"),
            "content": SimpleNamespace(
                card={
                    "config": {"wide_screen_mode": True},
                    "elements": [
                        {
                            "tag": "div",
                            "text": {
                                "tag": "lark_md",
                                "content": "ALARM: database CPU exceeded threshold",
                            },
                        },
                        {
                            "tag": "div",
                            "text": {
                                "tag": "lark_md",
                                "content": (
                                    "Sender: AWS Notifications <no-reply@example.com>\n"
                                    "Time: 2026-09-20 20:36\n\n"
                                    "> Previous alert context\n"
                                    "> Threshold was crossed again"
                                ),
                            },
                        },
                    ],
                },
            ),
        }
    )

    assert message is not None
    assert "ALARM: database CPU exceeded threshold" in message.text
    assert "Sender: AWS Notifications" in message.text
    assert "> Previous alert context" in message.text
    assert "[interactive]" not in message.text
    assert message.card_only


def test_regular_text_with_card_payload_is_not_deferred() -> None:
    message = normalize_message(
        {
            **_raw("p2p", "請分析這封郵件"),
            "content": SimpleNamespace(
                card={
                    "elements": [
                        {
                            "tag": "div",
                            "text": {"tag": "lark_md", "content": "Email preview"},
                        }
                    ]
                }
            ),
        }
    )

    assert message is not None
    assert not message.should_defer and not message.card_only
    assert message.user_text == "請分析這封郵件"
    assert "<feishu-shared-context>\nEmail preview\n</feishu-shared-context>" in message.text


def test_document_card_preserves_original_link_without_the_preview_anchor() -> None:
    message = normalize_message(
        {
            **_raw("p2p", "[interactive]"),
            "content": SimpleNamespace(
                card={
                    "header": {"title": {"tag": "plain_text", "content": "Deployment document"}},
                    "card_link": {"url": "https://example.feishu.cn/docx/Test123#share-section"},
                },
            ),
        }
    )
    assert message is not None
    assert message.card_only
    assert message.text == "Deployment document\nhttps://example.feishu.cn/docx/Test123"


def test_mail_card_accepts_the_top_level_title_from_feishu() -> None:
    message = normalize_message(
        {
            **_raw("p2p", "[interactive]"),
            "content": SimpleNamespace(
                card={
                    "title": "Release approval",
                    "elements": [{"tag": "lark_md", "content": "A shortened preview…"}],
                },
            ),
        }
    )

    assert message is not None
    assert message.card_only
    assert message.text == "Release approval\nA shortened preview…"


def test_group_reply_creates_a_thread_for_a_top_level_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    message = normalize_message(_raw("group", "@Agent hello", mentioned_bot=True, thread_id=None))
    assert message is not None
    assert message.thread_id is None

    async def run() -> None:
        async def handler(_message: InboundMessage) -> None:
            return None

        await channel.connect(handler)
        await channel.reply(message, "Updated scope.\n\n# 故事\n\n- Web\n- iOS")
        await channel.disconnect()

    asyncio.run(run())

    sdk_channel = _FakeSdkChannel.instance
    assert sdk_channel is not None
    assert sdk_channel.sent == [
        (
            "oc_1",
            {"markdown": "Updated scope.\n\n# 故事\n\n- Web\n- iOS"},
            {"reply_to": "om_1", "reply_in_thread": True},
        ),
    ]


def test_private_reply_is_sent_without_a_reply_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    message = normalize_message(_raw("p2p", "hello"))
    assert message is not None

    async def run() -> None:
        async def handler(_message: InboundMessage) -> None:
            return None

        await channel.connect(handler)
        await channel.reply(message, "Updated scope.\n\n# 故事\n\n- Web\n- iOS")
        await channel.disconnect()

    asyncio.run(run())

    sdk_channel = _FakeSdkChannel.instance
    assert sdk_channel is not None
    assert sdk_channel.sent == [
        ("oc_1", {"markdown": "Updated scope.\n\n# 故事\n\n- Web\n- iOS"}, {}),
    ]


@pytest.mark.parametrize("kind", ["image", "file"])
def test_channel_downloads_an_attachment_to_the_requested_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    kind: str,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    message = InboundMessage(
        event_id="om-1",
        message_id="om-1",
        chat_id="oc-1",
        chat_type="p2p",
        text="[image attachment]",
        sender_id="ou-1",
        sender_type="user",
    )

    async def run() -> Path:
        async def handler(_message: InboundMessage) -> None:
            return None

        await channel.connect(handler)
        if kind == "image":
            path = await channel.download_image(
                message, InboundImage("img-1", "screen.png"), tmp_path
            )
        else:
            path = await channel.download_file(
                message, InboundFile("file-1", "report.pdf", "om-file"), tmp_path
            )
        await channel.disconnect()
        return path

    path = asyncio.run(run())

    expected_path = "img-1.png" if kind == "image" else "file-1.pdf"
    assert path == (tmp_path / expected_path).resolve()
    assert path.read_bytes() == b"image"
    sdk_channel = _FakeSdkChannel.instance
    assert sdk_channel is not None
    assert sdk_channel.downloaded_resource_types == [kind]
    assert sdk_channel.downloaded_message_ids == ["om-1" if kind == "image" else "om-file"]
    assert sdk_channel.downloaded_file_names == ["screen.png" if kind == "image" else "report.pdf"]


def test_channel_enriches_a_reply_with_quoted_text_and_images(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    received: list[InboundMessage] = []
    raw = {
        **_raw("p2p", "请评估这个问题"),
        "reply": {"message_id": "om-parent"},
    }

    async def run() -> None:
        async def handler(message: InboundMessage) -> None:
            received.append(message)

        await channel.connect(handler)
        sdk_channel = _FakeSdkChannel.instance
        assert sdk_channel is not None
        sdk_channel.quoted_messages["om-parent"] = SimpleNamespace(
            body_text="原始问题 ![image](img-parent)",
            resources=[
                SimpleNamespace(
                    type="image",
                    file_key="img-parent",
                    file_name="original.png",
                )
            ],
        )
        message_handler = sdk_channel.handlers["message"]
        await message_handler(raw)
        await channel.disconnect()

    asyncio.run(run())

    assert received == [
        InboundMessage(
            event_id="om_1",
            message_id="om_1",
            chat_id="oc_1",
            chat_type="p2p",
            text=(
                "<feishu-quoted-message>\n"
                "原始问题 [image attachment]\n"
                "</feishu-quoted-message>\n\n"
                "请评估这个问题"
            ),
            sender_id="ou_1",
            sender_type="user",
            sent_ms=0,
            thread_id="thread-1",
            request_text="请评估这个问题",
            images=(
                InboundImage(
                    file_key="img-parent",
                    file_name="original.png",
                    source_message_id="om-parent",
                ),
            ),
        )
    ]


def test_channel_keeps_a_question_batched_with_its_email_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    card = {
        **_raw("p2p", "Release approval preview"),
        "id": "om-card",
        "raw_content_type": "interactive",
        "create_time": 1000,
        "content": SimpleNamespace(card={"title": "Release approval", "elements": []}),
    }
    question = {
        **_raw("p2p", "Does this affect us?"),
        "id": "om-question",
        "raw_content_type": "text",
        "create_time": 1280,
        "reply": {"message_id": "om-card"},
    }
    # Fetching the card payload can finish after normalizing the reply.
    batch = {
        **card,
        "body_text": "Does this affect us?\n\n[interactive]",
        "batched_sources": [question, card],
    }
    received: list[InboundMessage] = []
    channel = AgentFeishuChannel(AgentConfig())

    async def run() -> None:
        async def handler(message: InboundMessage) -> None:
            received.append(message)

        await channel.connect(handler)
        sdk = _FakeSdkChannel.instance
        assert sdk is not None
        sdk.quoted_messages["om-card"] = card
        await sdk.handlers["message"](batch)
        await channel.disconnect()

    asyncio.run(run())

    assert [message.message_id for message in received] == ["om-card", "om-question"]
    assert received[0].should_defer
    assert received[1].text == (
        "<feishu-quoted-message>\nRelease approval\n</feishu-quoted-message>\n\n"
        "Does this affect us?"
    )


def test_channel_keeps_each_image_id_in_a_batch_with_a_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    images = [
        {
            **_raw("p2p", f"![image](img-{index})"),
            "id": f"om-image-{index}",
            "raw_content_type": "image",
            "create_time": 1000 + index,
            "resources": [{"type": "image", "file_key": f"img-{index}"}],
        }
        for index in range(1, 4)
    ]
    question = {
        **_raw("p2p", "Compare the screenshots"),
        "id": "om-question",
        "raw_content_type": "text",
        "create_time": 1250,
    }
    batch = {
        **question,
        "body_text": "![image](img-1)\n\n![image](img-2)\n\n![image](img-3)\n\nCompare",
        "batched_sources": [*images, question],
    }
    received: list[InboundMessage] = []
    channel = AgentFeishuChannel(AgentConfig())

    async def run() -> None:
        async def handler(message: InboundMessage) -> None:
            received.append(message)

        await channel.connect(handler)
        sdk = _FakeSdkChannel.instance
        assert sdk is not None
        await sdk.handlers["message"](batch)
        await channel.disconnect()

    asyncio.run(run())

    assert [message.message_id for message in received] == [
        "om-image-1",
        "om-image-2",
        "om-image-3",
        "om-question",
    ]
    assert all(message.should_defer for message in received[:3])
    assert [message.images for message in received[:3]] == [
        (InboundImage(f"img-{index}"),) for index in range(1, 4)
    ]
    assert received[-1].user_text == "Compare the screenshots"
    assert received[-1].images == ()


def test_channel_enriches_first_group_thread_reply_from_raw_parent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    received: list[InboundMessage] = []
    raw = {
        **_raw("group", "@Agent 評估一下這個問題", mentioned_bot=True, thread_id=None),
        "raw": {"parent_id": "om-parent", "root_id": "om-parent"},
    }

    async def run() -> None:
        async def handler(message: InboundMessage) -> None:
            received.append(message)

        await channel.connect(handler)
        sdk_channel = _FakeSdkChannel.instance
        assert sdk_channel is not None
        sdk_channel.quoted_messages["om-parent"] = SimpleNamespace(
            body_text="原始問題",
            resources=(),
        )
        await sdk_channel.handlers["message"](raw)
        await channel.disconnect()

    asyncio.run(run())

    assert received == [
        InboundMessage(
            event_id="om_1",
            message_id="om_1",
            chat_id="oc_1",
            chat_type="group",
            text=(
                "<feishu-quoted-message>\n"
                "原始問題\n"
                "</feishu-quoted-message>\n\n"
                "@Agent 評估一下這個問題"
            ),
            sender_id="ou_1",
            sender_type="user",
            sent_ms=0,
            mentioned_agent=True,
            thread_id=None,
            root_id="om-parent",
            request_text="@Agent 評估一下這個問題",
        )
    ]


def test_quoted_image_download_uses_parent_message_id(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )
    message = InboundMessage(
        event_id="om-1",
        message_id="om-1",
        chat_id="oc-1",
        chat_type="p2p",
        text="quoted",
        sender_id="ou-1",
        sender_type="user",
        images=(
            InboundImage(
                file_key="img-parent",
                file_name="original.png",
                source_message_id="om-parent",
            ),
        ),
    )

    async def run() -> Path:
        async def handler(_message: InboundMessage) -> None:
            return None

        await channel.connect(handler)
        path = await channel.download_image(message, message.images[0], tmp_path)
        await channel.disconnect()
        return path

    path = asyncio.run(run())

    assert path.read_bytes() == b"image"
    sdk_channel = _FakeSdkChannel.instance
    assert sdk_channel is not None
    assert sdk_channel.downloaded_message_ids == ["om-parent"]
    assert sdk_channel.downloaded_file_names == ["original.png"]


def test_channel_dispatches_sdk_thread_callbacks_on_the_agent_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel,
            PolicyConfig=_FakePolicy,
            InboundConfig=_FakeInbound,
        ),
    )
    channel = AgentFeishuChannel(
        AgentConfig(feishu_app_id="cli_test", feishu_app_secret="secret-value")
    )

    async def run() -> None:
        loop = asyncio.get_running_loop()
        received: list[str] = []
        recalled: list[str] = []

        async def handler(message: InboundMessage) -> None:
            assert asyncio.get_running_loop() is loop
            received.append(message.message_id)

        async def on_recalled(message: RecalledMessage) -> None:
            assert asyncio.get_running_loop() is loop
            recalled.append(message.message_id)

        await channel.connect(handler, on_recalled)
        sdk_channel = _FakeSdkChannel.instance
        assert sdk_channel is not None

        async def sdk_events() -> None:
            await sdk_channel.handlers["message"](_raw("p2p", "hello"))
            await sdk_channel.raw_handlers["im.message.recalled_v1"](
                {
                    "header": {"event_id": "recall-event"},
                    "event": {"message_id": "om_1", "chat_id": "oc_1"},
                }
            )

        await asyncio.to_thread(asyncio.run, sdk_events())
        await channel.disconnect()
        assert received == recalled == ["om_1"]

    asyncio.run(run())


def test_access_checked_before_loading_quotes_and_when_recovering_history(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel, PolicyConfig=_FakePolicy, InboundConfig=_FakeInbound
        ),
    )
    channel = AgentFeishuChannel(AgentConfig(feishu_app_id="app", feishu_app_secret="fake"))
    access = AgentSessionStore(tmp_path).access
    channel.check_access = lambda message: access.evaluate("app", message)
    received: list[InboundMessage] = []
    fetched: list[str] = []
    raw = {**_raw("p2p", "question"), "reply": {"message_id": "parent"}, "create_time": 1}

    async def fetch(message_id: str) -> object:
        fetched.append(message_id)
        return raw

    async def handler(message: InboundMessage) -> None:
        received.append(message)

    async def run() -> None:
        await channel.connect(handler)
        sdk = _FakeSdkChannel.instance
        assert sdk is not None
        monkeypatch.setattr(sdk, "fetch_inbound_message", fetch)
        await sdk.handlers["message"](raw)
        assert not received and not fetched
        assert len(sdk.sent) == 1
        assert sdk.sent[0][0] == "oc_1" and sdk.sent[0][2] == {}
        assert "沒有使用 Lumon Agent 的權限" in str(sdk.sent[0][1])
        assert await channel.fetch_direct_history_message("oc_1", "om_1") is None
        assert len(sdk.sent) == 1
        fetched.clear()
        assert access.update("app", "user", "ou_1", "allowed")
        assert await channel.fetch_direct_history_message("oc_1", "om_1") is None
        assert fetched == ["om_1"]
        await sdk.handlers["message"]({**raw, "create_time": 4102444800000})
        assert fetched == ["om_1", "parent"]
        assert len(received) == 1 and access.permits("app", received[0])
        assert len(sdk.sent) == 1
        await channel.disconnect()

    asyncio.run(run())


def test_group_access_notice_only_replies_to_direct_mentions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        feishu_module,
        "_sdk_module",
        SimpleNamespace(
            FeishuChannel=_FakeSdkChannel, PolicyConfig=_FakePolicy, InboundConfig=_FakeInbound
        ),
    )
    channel = AgentFeishuChannel(AgentConfig(feishu_app_id="app", feishu_app_secret="fake"))
    access = AgentSessionStore(tmp_path).access
    channel.check_access = lambda message: access.evaluate("app", message)

    async def handler(message: InboundMessage) -> None:
        pytest.fail("Denied messages must not reach the agent.")

    async def run() -> None:
        await channel.connect(handler)
        sdk = _FakeSdkChannel.instance
        assert sdk is not None
        send = sdk.handlers["message"]
        await send(_raw("group", "ordinary chat"))
        await send(_raw("group", "bot reply", sender_type="bot", mentioned_bot=True))
        assert not sdk.sent and not access.entries("app")
        mention = _raw("group", "private content", mentioned_bot=True)
        await send(mention)
        await send(mention)
        assert len(sdk.sent) == 1
        chat, body, options = sdk.sent[0]
        assert chat == "oc_1" and options == {"reply_to": "om_1", "reply_in_thread": True}
        assert "尚未獲得授權" in str(body) and "private content" not in str(body)
        assert access.update("app", "group", "oc_1", "allowed")
        await send({**mention, "id": "om_2"})
        assert len(sdk.sent) == 2
        assert access.update("app", "group", "oc_1", "pending")
        assert access.update("app", "user", "ou_1", "allowed")
        await send({**mention, "id": "om_3"})
        assert len(sdk.sent) == 3
        await channel.disconnect()

    asyncio.run(run())
