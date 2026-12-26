"""Feishu WebSocket channel adapter for Agent's normalized message interface."""

from __future__ import annotations

import asyncio
import importlib
import logging
import re
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any, Literal, cast

from lumon.agents.agent.access import Admission
from lumon.agents.agent.config import AgentConfig
from lumon.agents.agent.model import (
    InboundFile,
    InboundImage,
    InboundMessage,
    RecalledMessage,
    ReplyStatus,
    unique_attachments,
)
from lumon.agents.agent.prompt import render_feishu_source
from lumon.agents.agent.reference_context import document_links, is_document_share
from lumon.errors import AgentRuntimeError
from lumon.tools.safety import sanitize_output

MessageHandler = Callable[[InboundMessage], Coroutine[object, object, None]]
RecallHandler = Callable[[RecalledMessage], Coroutine[object, object, None]]
_RECALL_EVENT_TYPE = "im.message.recalled_v1"
_IMAGE_MARKER = re.compile(r"!\[[^\]\n]*\]\(([^)\n]+)\)")
_FILE_MARKER = re.compile(r'<file key="[^"]+"(?: name="[^"]*")?\s*/>')
_IMAGE_LABEL = "[image attachment]"
_FILE_LABEL = "[file attachment]"
_REPLY_CHUNK_LIMIT = 3500

# Load the SDK before ``asyncio.run`` creates Agent's runtime loop. The SDK's
# WebSocket client captures a module-level loop during import and later runs
# its synchronous starter on that loop; importing it inside Agent's loop causes
# the SDK to call ``run_until_complete`` on an already-running loop.
try:
    _sdk_module: Any | None = importlib.import_module("lark_channel")
    _sdk_import_error: ImportError | None = None
except ImportError as exc:
    _sdk_module = None
    _sdk_import_error = exc


class UnconfirmedReply(AgentRuntimeError):
    """Feishu may have received part or all of this reply."""


async def send_reply(
    channel: AgentFeishuChannel | None, message: InboundMessage, text: str
) -> ReplyStatus:
    if channel is None:
        return "failed"
    try:
        await channel.reply(message, sanitize_output(text))
    except (UnconfirmedReply, TimeoutError):
        return "unknown"
    except AgentRuntimeError:
        return "failed"
    return "sent"


class AgentFeishuChannel:
    """Keep the third-party Channel SDK behind one concrete integration module."""

    def __init__(self, config: AgentConfig) -> None:
        self.config = config
        self.check_access: Callable[[InboundMessage], Admission] | None = None
        self._notified_ids: deque[str] = deque(maxlen=256)
        self._channel: Any = None
        self._handler: MessageHandler | None = None
        self._recall_handler: RecallHandler | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def _new_channel(self) -> Any:
        module = _sdk_module
        if module is None:
            raise AgentRuntimeError(
                "The lark-channel-sdk dependency is unavailable; reinstall Lumon."
            ) from _sdk_import_error
        return module.FeishuChannel(
            app_id=self.config.feishu_app_id,
            app_secret=self.config.feishu_app_secret,
            # Deliver candidates to the local gate so new applicants remain visible.
            policy=module.PolicyConfig(
                dm_policy="open",
                group_policy="open",
                require_mention=True,
            ),
            inbound=module.InboundConfig(
                drop_self_sent=True,
                expand_merge_forward=True,
                fetch_interactive_card=True,
                include_raw=True,
            ),
            # Transport timeouts can follow a successful write. Do not replay them.
            outbound=module.OutboundConfig(
                retry=module.RetryConfig(max_attempts=1),
                text_chunk_limit=_REPLY_CHUNK_LIMIT,
            ),
        )

    @classmethod
    def for_resend(cls, config: AgentConfig) -> AgentFeishuChannel:
        """The SDK can send via HTTP without starting another WebSocket consumer."""
        channel = cls(config)
        try:
            channel._channel = channel._new_channel()
        except Exception as exc:
            raise AgentRuntimeError("Cannot initialize Feishu reply delivery.") from exc
        return channel

    async def connect(
        self,
        on_message: MessageHandler,
        on_recalled: RecallHandler | None = None,
    ) -> None:
        """Start the WebSocket transport and wait for the connection to be ready."""

        self._handler = on_message
        self._recall_handler = on_recalled
        self._loop = asyncio.get_running_loop()
        try:
            self._channel = self._new_channel()
            self._channel.on("message", self._on_sdk_message)
            self._channel.on("error", self._on_sdk_error)
            if on_recalled is not None:
                raw_event_subscriber = getattr(self._channel, "on_raw_event", None)
                if not callable(raw_event_subscriber):
                    raise AgentRuntimeError(
                        "The lark-channel-sdk dependency cannot receive recall events."
                    )
                raw_event_subscriber(_RECALL_EVENT_TYPE, self._on_sdk_recalled)
            await self._channel.start_background()
        except Exception as exc:
            raise AgentRuntimeError("Feishu WebSocket connection failed.") from exc

    async def disconnect(self) -> None:
        """Close the SDK connection when the owning service stops."""

        channel = self._channel
        self._channel = None
        self._handler = None
        self._recall_handler = None
        self._loop = None
        if channel is None:
            return
        try:
            await channel.disconnect()
        except Exception as exc:
            raise AgentRuntimeError("Feishu WebSocket disconnect failed.") from exc

    async def direct_history_ids(
        self, chat_id: str, *, start_ms: int, end_ms: int
    ) -> AsyncIterator[str]:
        """List messages from users in the requested direct chat and time range."""

        channel = self._channel
        if channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        try:
            requests = importlib.import_module("lark_channel.api.im.v1.model.list_message_request")
            page_token = ""
            while True:
                builder = (
                    requests.ListMessageRequest.builder()
                    .container_id_type("chat")
                    .container_id(chat_id)
                    .start_time(str(start_ms // 1000))
                    .end_time(str((end_ms + 999) // 1000))
                    .sort_type("ByCreateTimeAsc")
                    .page_size(50)
                )
                if page_token:
                    builder.page_token(page_token)
                response = await channel.client.im.v1.message.alist(builder.build())
                if not response.success() or response.data is None:
                    raise AgentRuntimeError("Feishu rejected the chat history request.")
                page = response.data
                for item in page.items or ():
                    message_id = _history_message_id(item, chat_id, start_ms, end_ms)
                    if message_id is not None:
                        yield message_id
                if not page.has_more:
                    return
                next_token: object = page.page_token
                if not isinstance(next_token, str) or not next_token or next_token == page_token:
                    raise AgentRuntimeError("Feishu history has an invalid next page.")
                page_token = next_token
        except AgentRuntimeError:
            raise
        except Exception as exc:
            raise AgentRuntimeError("Feishu chat history could not be read.") from exc

    async def fetch_direct_history_message(
        self, chat_id: str, message_id: str
    ) -> InboundMessage | None:
        """Load a history item through the SDK's normal content and resource pipeline."""

        if self._channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        try:
            raw = await self._channel.fetch_inbound_message(message_id)
        except Exception as exc:
            raise AgentRuntimeError("Feishu history message could not be read.") from exc
        if _raw_message_value(_value(raw, "raw", {}), "deleted") is True:
            return None
        message = normalize_message(raw)
        if (
            message is None
            or message.chat_id != chat_id
            or message.message_id != message_id
            or message.sender_type.casefold() != "user"
        ):
            return None
        # The history endpoints omit chat_type. The caller lists only known DMs.
        direct_message = replace(message, chat_type="p2p")
        if self.check_access is not None:
            approved = self.check_access(direct_message).approved
            if approved is None:
                return None
            direct_message = approved
        return await self._attach_quoted_message(direct_message, raw)

    async def add_typing(self, message_id: str) -> str | None:
        """Add the SDK's ``Typing`` reaction to an inbound message."""

        if self._channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        add_typing = getattr(self._channel, "add_typing_reaction", None)
        if not callable(add_typing):
            raise AgentRuntimeError("Feishu typing reactions are unavailable.")
        try:
            add_typing_call = cast(Callable[[str], Awaitable[object]], add_typing)
            reaction_id: object = await add_typing_call(message_id)
        except Exception as exc:
            raise AgentRuntimeError("Feishu typing reaction could not be added.") from exc
        return reaction_id if isinstance(reaction_id, str) and reaction_id else None

    async def add_got_it(self, message_id: str) -> None:
        """Acknowledge an accepted steering message with Feishu's Get reaction."""

        if self._channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        try:
            result: object = await self._channel.add_reaction(message_id, "Get")
        except Exception as exc:
            raise AgentRuntimeError("Feishu acknowledgment reaction failed.") from exc
        if getattr(result, "success", False) is not True:
            raise AgentRuntimeError("Feishu acknowledgment reaction failed.")

    async def remove_typing(self, message_id: str, reaction_id: str) -> None:
        """Remove a Typing reaction previously created by :meth:`add_typing`."""

        if self._channel is None:
            return
        remove_typing = getattr(self._channel, "remove_typing_reaction", None)
        if not callable(remove_typing):
            return
        try:
            remove_typing_call = cast(
                Callable[[str, str], Awaitable[object]],
                remove_typing,
            )
            await remove_typing_call(message_id, reaction_id)
        except Exception as exc:
            raise AgentRuntimeError("Feishu typing reaction could not be removed.") from exc

    async def download_image(
        self,
        message: InboundMessage,
        image: InboundImage,
        destination: Path,
    ) -> Path:
        """Download one inbound image into a temporary Agent input directory."""

        return await self._download_attachment(message, image, destination, kind="image")

    async def download_file(
        self,
        message: InboundMessage,
        file: InboundFile,
        destination: Path,
    ) -> Path:
        """Download one inbound file into a temporary Agent input directory."""

        return await self._download_attachment(message, file, destination, kind="file")

    async def _download_attachment(
        self,
        message: InboundMessage,
        attachment: InboundImage | InboundFile,
        destination: Path,
        *,
        kind: Literal["image", "file"],
    ) -> Path:
        if self._channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        download = getattr(self._channel, "download_resource_to_file", None)
        if not callable(download):
            raise AgentRuntimeError(f"Feishu {kind} downloads are unavailable.")
        try:
            download_call = cast(Callable[..., Awaitable[object]], download)
            downloaded = await download_call(
                attachment.file_key,
                resource_type=kind,
                message_id=attachment.source_message_id or message.message_id,
                dest_dir=destination,
                file_name=attachment.file_name,
            )
        except Exception as exc:
            raise AgentRuntimeError(f"Feishu {kind} download failed.") from exc
        if not isinstance(downloaded, (str, Path)):
            raise AgentRuntimeError(f"Feishu {kind} download returned no file.")
        path = Path(downloaded)
        try:
            path = path.resolve()
            path.relative_to(destination.resolve())
        except (OSError, ValueError) as exc:
            raise AgentRuntimeError(f"Feishu {kind} download returned an unsafe path.") from exc
        if not path.is_file():
            raise AgentRuntimeError(f"Feishu {kind} download returned no file.")
        return path

    async def reply(self, message: InboundMessage, text: str) -> None:
        """Reply in the source chat and thread without exposing SDK details."""

        if self._channel is None:
            raise AgentRuntimeError("Feishu channel is not connected.")
        options: dict[str, object] = {}
        if message.is_group:
            # A top-level group message has no thread metadata yet, but the
            # Agent's response should create a Feishu reply thread instead of
            # a flat quote. Private chats must remain direct messages.
            options = {
                "reply_to": message.message_id,
                "reply_in_thread": True,
                "reply_target_gone": "fail",
            }
        try:
            result = await self._channel.send(
                message.chat_id,
                {"markdown": text},
                options,
            )
        except Exception as exc:
            raise UnconfirmedReply("Feishu reply delivery is unknown.") from exc
        if getattr(result, "success", None) is True:
            return
        # The SDK discards successful chunk IDs when a later chunk fails.
        code = getattr(getattr(result, "error", None), "code", None)
        rejected = code in {"format_error", "target_revoked", "rate_limited", "permission_denied"}
        if rejected and len(text) <= _REPLY_CHUNK_LIMIT:
            raise AgentRuntimeError("Feishu rejected the reply.")
        raise UnconfirmedReply("Feishu reply delivery is unknown.")

    async def admit_live(self, message: InboundMessage) -> InboundMessage | None:
        """Only live requests can trigger a notice. Never fetch denied content."""
        if self.check_access is None:
            return message
        decision = self.check_access(message)
        if decision.missing_access and message.message_id not in self._notified_ids:
            self._notified_ids.append(message.message_id)
            notice = "你目前沒有使用 Lumon Agent 的權限。請聯絡管理員，獲准後再傳送訊息。"
            if message.is_group:
                notice = "你或此群組尚未獲得授權。請聯絡管理員，獲准後再 @ 我。"
            try:
                await self.reply(message, notice)
            except AgentRuntimeError:
                logging.getLogger(__name__).warning("Could not send Feishu access notice.")
        return decision.approved

    async def _on_sdk_message(self, raw_message: Any) -> None:
        handler, loop = self._handler, self._loop
        if handler is None or loop is None:
            return
        for message, source in _inbound_sources(raw_message):
            approved = await self.admit_live(message)
            if approved is None:
                continue
            message = await self._attach_quoted_message(approved, source)
            await _dispatch_to_agent(loop, handler(message))

    async def _attach_quoted_message(
        self,
        message: InboundMessage,
        raw_message: object,
    ) -> InboundMessage:
        """Fetch the explicitly replied-to message and merge its context."""

        quoted_message_id = _reply_message_id(raw_message)
        if message.should_defer or not quoted_message_id or self._channel is None:
            return message
        fetch = getattr(self._channel, "fetch_inbound_message", None)
        if not callable(fetch):
            return message
        try:
            fetch_call = cast(Callable[[str], Awaitable[object]], fetch)
            quoted = await fetch_call(quoted_message_id)
        except Exception:
            # Quoted content is best-effort. A missing permission or recalled
            # parent must not discard the user's current question.
            return message
        if quoted is None:
            return message

        quoted_images, quoted_files = _attachment_references(
            _value(quoted, "resources", ()),
            source_message_id=quoted_message_id,
        )
        quoted_text = _replace_attachment_markers(
            _message_text(quoted), quoted_images, quoted_files
        )
        if not quoted_text and not quoted_images and not quoted_files:
            return message
        text = message.text
        if quoted_text:
            text = f"{render_feishu_source('feishu-quoted-message', quoted_text)}\n\n{text}"
        return replace(
            message,
            text=text,
            request_text=message.user_text,
            images=unique_attachments((*message.images, *quoted_images)),
            files=unique_attachments((*message.files, *quoted_files)),
        )

    async def _on_sdk_recalled(self, raw_message: Any) -> None:
        handler, loop = self._recall_handler, self._loop
        if handler is None or loop is None:
            return
        message = normalize_recalled_message(raw_message)
        if message is not None:
            await _dispatch_to_agent(loop, handler(message))

    async def _on_sdk_error(self, _error: Any) -> None:
        """Consume SDK error callbacks without echoing potentially sensitive details."""

        return None


def _history_message_id(item: object, chat_id: str, start_ms: int, end_ms: int) -> str | None:
    if _value(item, "chat_id", None) != chat_id or _value(item, "deleted", None) is not False:
        return None
    sender = _value(item, "sender", None)
    if _value(sender, "sender_type", None) != "user":
        return None
    created_at = _value(item, "create_time", None)
    if not isinstance(created_at, (str, int)):
        return None
    try:
        created_ms = int(created_at)
    except ValueError:
        return None
    if not start_ms <= created_ms <= end_ms:
        return None
    message_id = _value(item, "message_id", None)
    return message_id if isinstance(message_id, str) and message_id else None


async def _dispatch_to_agent(
    loop: asyncio.AbstractEventLoop, callback: Coroutine[object, object, None]
) -> None:
    # The SDK calls handlers on its own thread. Agent queues and tasks share one loop.
    if asyncio.get_running_loop() is loop:
        await callback
    else:
        await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(callback, loop))


def _inbound_sources(raw: object) -> tuple[tuple[InboundMessage, object], ...]:
    batch = _value(raw, "batched_sources", None)
    if isinstance(batch, list):
        batch_items = cast(list[object], batch)
        sources = [
            (message, source)
            for source in batch_items
            if (message := normalize_message(source)) is not None
        ]
        conversations = {
            (message.conversation_key, message.sender_id, message.admitted)
            for message, _ in sources
        }
        if (
            len(sources) != len(batch_items)
            or len(conversations) > 1
            or any(
                message.should_defer or message.images or message.files for message, _ in sources
            )
        ):
            # The SDK's merged message carries only the last source's message ID.
            return tuple(sorted(sources, key=_source_batch_order))
        if sources and (merged := normalize_message(raw)) is not None:
            # A batch can span the instant an administrator approved the sender.
            earliest = min(message.sent_ms or 0 for message, _ in sources)
            return ((replace(merged, sent_ms=earliest), raw),)
    message = normalize_message(raw)
    return ((message, raw),) if message is not None else ()


def _source_batch_order(source: tuple[InboundMessage, object]) -> tuple[int, bool]:
    message, raw = source
    timestamp = _value(raw, "create_time", 0)
    return (timestamp if isinstance(timestamp, int) else 0, not message.should_defer)


def _is_sdk_card(raw: object) -> bool:
    return _value(raw, "raw_content_type", None) == "interactive"


def normalize_message(raw: object) -> InboundMessage | None:
    """Convert an SDK message into the small message contract Agent consumes."""

    message_id = _text(_value(raw, "id", _value(raw, "message_id", "")))
    conversation = _value(raw, "conversation", {})
    sender = _value(raw, "sender", {})
    chat_id = _text(_value(raw, "chat_id", _value(conversation, "chat_id", "")))
    chat_type = _text(_value(raw, "chat_type", _value(conversation, "chat_type", "unknown")))
    images, files = _attachment_references(_value(raw, "resources", ()))
    text, card_only, request_text = _normalize_content(raw, images, files)
    reply_message_id = _reply_message_id(raw)
    sender_id = _text(_value(sender, "open_id", _value(raw, "sender_id", ""))).strip()
    sender_type = _text(_value(raw, "sender_type", _value(sender, "sender_type", "unknown")))
    if not sender_type:
        sender_type = "unknown"
    mentioned_bot = _value(raw, "mentioned_bot", False) is True
    # An @mention by itself can register a group, but cannot start a turn.
    if (
        not message_id
        or not chat_id
        or not (text or images or files or reply_message_id or mentioned_bot)
    ):
        return None

    sender_is_bot = bool(_value(raw, "sender_is_bot", _value(sender, "is_bot", False)))
    if sender_is_bot:
        sender_type = "bot"
    created = _value(raw, "create_time", 0)
    sent_ms = int(created) if isinstance(created, (int, str)) and str(created).isdecimal() else 0
    raw_message = _value(raw, "raw", {})
    thread_id = _optional_text(
        _value(
            conversation,
            "thread_id",
            _value(raw, "thread_id", _raw_message_value(raw_message, "thread_id")),
        )
    )
    root_id = _optional_text(
        _value(
            raw,
            "root_id",
            _value(
                conversation,
                "root_id",
                _value(
                    conversation,
                    "root_message_id",
                    _raw_message_value(raw_message, "root_id"),
                ),
            ),
        )
    )
    return InboundMessage(
        event_id=message_id,
        message_id=message_id,
        chat_id=chat_id,
        chat_type=chat_type,
        text=text,
        sender_id=sender_id,
        sender_type=sender_type,
        mentioned_agent=mentioned_bot,
        sent_ms=sent_ms,
        thread_id=thread_id,
        root_id=root_id,
        images=images,
        card_only=card_only,
        sender_union_id=_optional_text(_value(sender, "union_id", None)),
        files=files,
        request_text=request_text,
    )


def _normalize_content(
    raw: object,
    images: tuple[InboundImage, ...],
    files: tuple[InboundFile, ...],
) -> tuple[str, bool, str | None]:
    content = _value(raw, "content", None)
    plain_text = _plain_message_text(raw)
    preview = _interactive_card_text(content)
    card_only = _is_sdk_card(raw) or (
        _interactive_card_payload(content) is not None
        and (not plain_text or plain_text.casefold() in {"[interactive]", "[card]"})
    )
    if card_only:
        return _replace_attachment_markers(preview or plain_text, images, files), True, None

    body = _replace_attachment_markers(plain_text, images, files)
    if _value(raw, "raw_content_type", None) in {"image", "file", "merge_forward"}:
        return body, False, ""
    request = body
    if images or files:
        request = body.replace(_IMAGE_LABEL, "").replace(_FILE_LABEL, "").strip()
    if is_document_share(request):
        request = ""
    if preview and preview != body:
        card = render_feishu_source("feishu-shared-context", preview)
        body = f"{card}\n\n{body}"
    return body, False, request if request != body else None


def normalize_recalled_message(raw: object) -> RecalledMessage | None:
    """Convert a raw Feishu recall event into the cancellation contract."""

    event = _value(raw, "event", raw)
    header = _value(raw, "header", {})
    message_id = _text(_value(event, "message_id", _value(raw, "message_id", ""))).strip()
    chat_id = _optional_text(_value(event, "chat_id", _value(raw, "chat_id", None)))
    event_id = _text(_value(header, "event_id", "")).strip()
    if not event_id:
        recall_time = _text(_value(event, "recall_time", "")).strip()
        event_id = f"recall:{message_id}:{recall_time}" if message_id else ""
    if not message_id or not event_id:
        return None
    return RecalledMessage(event_id=event_id, message_id=message_id, chat_id=chat_id)


def _value(value: object, name: str, default: object) -> object:
    if isinstance(value, Mapping):
        return cast(Mapping[str, object], value).get(name, default)
    return getattr(value, name, default)


def _text(value: object) -> str:
    return value if isinstance(value, str) else str(value) if value is not None else ""


def _optional_text(value: object) -> str | None:
    text = _text(value).strip()
    return text or None


def _message_text(raw: object) -> str:
    card_text = _interactive_card_text(_value(raw, "content", None))
    if card_text:
        return card_text
    return _plain_message_text(raw)


def _plain_message_text(raw: object) -> str:
    return _text(
        _value(
            raw,
            "body_text",
            _value(raw, "content_text", _value(raw, "safe_content_text", "")),
        )
    ).strip()


def _interactive_card_text(content: object) -> str:
    """Render the available text and document links from an interactive card.

    The channel SDK exposes the re-fetched CardKit payload as
    ``InboundMessage.content.card``. Its built-in renderer only understands
    CardKit v2 text tags, while email notifications commonly use CardKit v1
    ``lark_md`` elements. Read both shapes so email and document previews reach
    the Agent even when the SDK only renders ``[interactive]``.
    """

    card = _interactive_card_payload(content)
    if card is None:
        return ""

    lines: list[str] = []

    def visit(node: object) -> None:
        node_mapping = _mapping(node)
        if node_mapping is not None:
            tag = _text(node_mapping.get("tag", "")).casefold()
            if tag in {"markdown", "lark_md", "plain_text", "text", "md"}:
                value = node_mapping.get("content", node_mapping.get("text", ""))
                if isinstance(value, str) and value.strip():
                    lines.append(value.strip())
                return
            if tag == "a":
                label = node_mapping.get("text", node_mapping.get("content", ""))
                href = node_mapping.get("href", "")
                if isinstance(label, str) and label.strip():
                    lines.append(label.strip())
                if isinstance(href, str) and href.strip() and href.strip() != label:
                    lines.append(href.strip())
                return
            for key, value in node_mapping.items():
                if key in {"tag", "schema", "config", "value", "options", "i18n_elements"}:
                    continue
                if key in {"url", "pc_url", "default_url"} and isinstance(value, str):
                    lines.extend(document_links(value))
                    continue
                visit(value)
            return
        if isinstance(node, (list, tuple)):
            for item in cast(list[object] | tuple[object, ...], node):
                visit(item)

    visit(card.get("header", {}))
    if not lines:
        title = _optional_text(card.get("title"))
        if title:
            lines.append(title)
    if "body" in card:
        visit(card.get("body"))
    elif "elements" in card:
        visit(card.get("elements"))
    elif "i18n_elements" in card:
        locales = _mapping(card.get("i18n_elements"))
        if locales is not None:
            first_locale = next(iter(locales.values()), ())
            visit(first_locale)
    visit(card.get("card_link", {}))

    deduplicated: list[str] = []
    for line in lines:
        if not deduplicated or deduplicated[-1] != line:
            deduplicated.append(line)
    return "\n".join(deduplicated).strip()


def _interactive_card_payload(content: object) -> Mapping[str, object] | None:
    card = _mapping(_value(content, "card", None))
    if card is not None:
        return card
    mapping = _mapping(content)
    if mapping is None:
        return None
    if any(key in mapping for key in ("header", "body", "elements", "i18n_elements")):
        return mapping
    return None


def _mapping(value: object) -> Mapping[str, object] | None:
    if not isinstance(value, Mapping):
        return None
    return cast(Mapping[str, object], value)


def _reply_message_id(raw: object) -> str | None:
    direct_id = _optional_text(
        _value(
            raw,
            "reply_to_message_id",
            _value(raw, "parent_id", _value(raw, "reply_to", None)),
        )
    )
    if direct_id:
        return direct_id
    reply = _value(raw, "reply", None)
    reply_id = _optional_text(_value(reply, "message_id", _value(reply, "id", None)))
    if reply_id:
        return reply_id
    raw_parent_id = _optional_text(_raw_message_value(_value(raw, "raw", {}), "parent_id"))
    if raw_parent_id:
        return raw_parent_id
    return _optional_text(_raw_message_value(_value(raw, "raw", {}), "root_id"))


def _raw_message_value(raw_message: object, name: str) -> object | None:
    """Read a field from the SDK's original Feishu message payload."""

    value = _value(raw_message, name, None)
    if value is not None:
        return value
    nested_message = _value(raw_message, "message", None)
    return _value(nested_message, name, None)


def _replace_attachment_markers(
    text: str, images: tuple[InboundImage, ...], files: tuple[InboundFile, ...]
) -> str:
    if images:
        image_keys = {image.file_key for image in images}
        text = _IMAGE_MARKER.sub(
            lambda match: _IMAGE_LABEL if match[1] in image_keys else match[0], text
        )
    if files:
        text = _FILE_MARKER.sub(_FILE_LABEL, text)
    return text.strip()


def _attachment_references(
    resources: object,
    *,
    source_message_id: str | None = None,
) -> tuple[tuple[InboundImage, ...], tuple[InboundFile, ...]]:
    if not isinstance(resources, (list, tuple)):
        return (), ()
    images: list[InboundImage] = []
    files: list[InboundFile] = []
    resource_values = cast(list[object] | tuple[object, ...], resources)
    for resource in resource_values:
        kind = _text(_value(resource, "type", "")).casefold()
        file_key = _text(_value(resource, "file_key", "")).strip()
        if not file_key:
            continue
        file_name = _optional_text(_value(resource, "file_name", None))
        if kind == "image":
            images.append(InboundImage(file_key, file_name, source_message_id))
        elif kind == "file":
            files.append(InboundFile(file_key, file_name, source_message_id))
    return unique_attachments(images), unique_attachments(files)
