"""Messenger conversations as a source.

Every rule that reads a Graph response lives here (``_parse_message`` and the
helpers next to it), so a difference between Meta's documentation and a real
response is fixed in one place.

Nothing in this module logs message text, names or attachment URLs: only IDs
and counts. The Page token is sent by :mod:`business_page_relay.graph` in a
header and never appears in a URL or a log line.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from business_page_relay.config import ConfigError, Page
from business_page_relay.events import Attachment, Event, inbox_link
from business_page_relay.graph import GraphClient
from business_page_relay.sources import PollResult
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)

PAGE_LIMIT = 25
UNKNOWN_SENDER = "Unknown sender"

CONVERSATION_FIELDS = (
    "id,updated_time,messages.limit(25){id,created_time,from,message,"
    "attachments{mime_type,name,image_data{url},video_data{url},file_url},sticker}"
)
MESSAGE_FIELDS = (
    "id,created_time,from,message,"
    "attachments{mime_type,name,image_data{url},video_data{url},file_url},sticker"
)


def parse_graph_time(value: str) -> datetime:
    """Parse a Graph time such as ``2026-11-27T09:00:00+0000`` and return UTC."""
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S%z").astimezone(timezone.utc)


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str | None:
    """A non-empty string, or None."""
    return value if isinstance(value, str) and value else None


def _parse_time_or_none(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return parse_graph_time(value)
    except ValueError:
        return None


def _message_time(raw: Any) -> datetime | None:
    return _parse_time_or_none(_as_dict(raw).get("created_time"))


def _has_next(paging: Any) -> bool:
    """Meta's paging block is only followed when it offers another page."""
    return bool(isinstance(paging, dict) and paging.get("next"))


def _after_cursor(paging: Any) -> str | None:
    """The ``after`` value to repeat the same request with, never a next URL."""
    if not isinstance(paging, dict):
        return None
    value = _as_dict(paging.get("cursors")).get("after")
    return value if isinstance(value, str) and value else None


def _sort_key(event: Event) -> tuple[datetime, str]:
    return (event.created_time, event.event_id)


def _url_of(container: Any) -> str | None:
    return _text(_as_dict(container).get("url"))


def _attachments(raw: Mapping[str, Any]) -> tuple[Attachment, ...]:
    """The message's attachments in order, then a sticker if there is one."""
    items: list[Attachment] = []
    for entry in _as_list(_as_dict(raw.get("attachments")).get("data")):
        entry = _as_dict(entry)
        mime = entry.get("mime_type")
        mime = mime if isinstance(mime, str) else ""
        file_url = _text(entry.get("file_url"))
        if entry.get("image_data"):
            items.append(Attachment("image", _url_of(entry.get("image_data"))))
        elif entry.get("video_data"):
            items.append(Attachment("video", _url_of(entry.get("video_data"))))
        elif mime.startswith("audio/"):
            items.append(Attachment("audio", file_url))
        elif file_url:
            items.append(Attachment("file", file_url))
        else:
            items.append(Attachment("other", None))
    sticker = raw.get("sticker")
    if isinstance(sticker, str) and sticker:
        items.append(Attachment("sticker", sticker))
    return tuple(items)


def _parse_message(page: Page, conversation_id: str, raw: Mapping[str, Any]) -> Event:
    """One Graph message object as one Event."""
    sender = _as_dict(raw.get("from"))
    text = raw.get("message")
    return Event(
        source="messenger",
        page_id=page.id,
        page_name=page.name,
        event_id=str(raw["id"]),
        thread_id=conversation_id,
        sender_id=str(sender.get("id") or ""),
        sender_name=_text(sender.get("name")) or UNKNOWN_SENDER,
        text=text if isinstance(text, str) and text else None,
        attachments=_attachments(raw),
        created_time=parse_graph_time(str(raw["created_time"])),
        link=inbox_link(page.id),
    )


def _event_or_none(page: Page, conversation_id: str, raw: Any) -> Event | None:
    """Parse one message, or skip it when a field this version needs is missing."""
    if not isinstance(raw, dict):
        return None
    try:
        return _parse_message(page, conversation_id, raw)
    except (KeyError, TypeError, ValueError):
        return None


def _newest(events: list[Event], count: int) -> tuple[Event, ...]:
    """The newest ``count`` events, returned oldest first."""
    if count <= 0 or not events:
        return ()
    chosen = sorted(events, key=_sort_key, reverse=True)[:count]
    return tuple(sorted(chosen, key=_sort_key))


def _parse_cursor(page: Page, value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ConfigError(
            f"page {page.name!r}: source messenger cursor {value!r}"
            " is not an ISO 8601 time"
        ) from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


class MessengerSource:
    """Polls one Page's Messenger conversations for new customer messages.

    The cursor is the ``created_time`` of the newest message seen, stored as UTC
    ISO 8601. The first run marks the whole inbox as seen, so it never floods;
    ``backfill`` sends the newest N customer messages of that first page.
    """

    name = "messenger"

    def __init__(
        self,
        graph: GraphClient,
        environ: Mapping[str, str],
        backfill: int = 0,
        max_pages: int = 10,
    ) -> None:
        self._graph = graph
        self._environ = environ
        self._backfill = max(0, backfill)
        self._max_pages = max(1, max_pages)

    async def poll(self, page: Page, store: SeenStore) -> PollResult:
        token = self._token(page)
        stored = store.get_cursor(page.id, self.name)
        if stored is None:
            return await self._first_run(page, token)
        return await self._normal_poll(page, token, _parse_cursor(page, stored))

    def _token(self, page: Page) -> str:
        value = (self._environ.get(page.token_env) or "").strip()
        if not value:
            raise ConfigError(
                f"page {page.name!r}: env var {page.token_env} is missing"
            )
        return value

    def _conversations_path(self, page: Page) -> str:
        return f"{page.id}/conversations"

    def _conversations_params(self, after: str | None = None) -> dict[str, str]:
        params = {
            "platform": "messenger",
            "limit": str(PAGE_LIMIT),
            "fields": CONVERSATION_FIELDS,
        }
        if after is not None:
            params["after"] = after
        return params

    async def _first_run(self, page: Page, token: str) -> PollResult:
        """Read the first conversations page only, mark it seen, no flood."""
        body = await self._graph.get(
            self._conversations_path(page), token, self._conversations_params()
        )
        newest: datetime | None = None
        candidates: list[Event] = []
        for conversation in _as_list(body.get("data")):
            conversation = _as_dict(conversation)
            conversation_id = _text(conversation.get("id"))
            if conversation_id is None:
                continue
            messages = _as_dict(conversation.get("messages"))
            for raw in _as_list(messages.get("data")):
                when = _message_time(raw)
                if when is not None and (newest is None or when > newest):
                    newest = when
                event = _event_or_none(page, conversation_id, raw)
                if event is not None and event.sender_id != page.id:
                    candidates.append(event)
        cursor = newest if newest is not None else datetime.now(timezone.utc)
        return PollResult(_newest(candidates, self._backfill), cursor.isoformat())

    async def _normal_poll(
        self, page: Page, token: str, cursor: datetime
    ) -> PollResult:
        events: list[Event] = []
        times: list[datetime] = []
        after: str | None = None
        pages = 0
        while True:
            if pages >= self._max_pages:
                logger.warning(
                    "page %s: stopped after %d conversation pages, more remain",
                    page.id,
                    pages,
                )
                break
            body = await self._graph.get(
                self._conversations_path(page),
                token,
                self._conversations_params(after),
            )
            pages += 1
            if await self._read_conversation_page(
                page, token, body, cursor, events, times
            ):
                break
            paging = body.get("paging")
            if not _has_next(paging):
                break
            after = _after_cursor(paging)
            if after is None:
                break

        newest = max([cursor, *times]) if times else cursor
        events.sort(key=_sort_key)
        return PollResult(tuple(events), newest.isoformat())

    async def _read_conversation_page(
        self,
        page: Page,
        token: str,
        body: Mapping[str, Any],
        cursor: datetime,
        events: list[Event],
        times: list[datetime],
    ) -> bool:
        """Read one page of conversations; True when a conversation is too old.

        Conversations arrive newest first, so the first one older than the
        cursor means every later conversation is older too.
        """
        for conversation in _as_list(body.get("data")):
            conversation = _as_dict(conversation)
            updated = _parse_time_or_none(conversation.get("updated_time"))
            if updated is not None and updated < cursor:
                return True
            conversation_id = _text(conversation.get("id"))
            if conversation_id is None:
                continue
            await self._read_conversation(
                page, token, conversation_id, conversation, cursor, events, times
            )
        return False

    async def _read_conversation(
        self,
        page: Page,
        token: str,
        conversation_id: str,
        conversation: Mapping[str, Any],
        cursor: datetime,
        events: list[Event],
        times: list[datetime],
    ) -> None:
        messages = _as_dict(conversation.get("messages"))
        inline = _as_list(messages.get("data"))
        all_at_or_after = bool(inline)
        for raw in inline:
            when = _message_time(raw)
            if when is None:
                continue
            times.append(when)
            if when < cursor:
                all_at_or_after = False
                continue
            event = _event_or_none(page, conversation_id, raw)
            if event is not None and event.sender_id != page.id:
                events.append(event)

        paging = messages.get("paging")
        after = _after_cursor(paging)
        if not (all_at_or_after and _has_next(paging) and after is not None):
            return
        await self._read_message_pages(
            page, token, conversation_id, cursor, after, events, times
        )

    async def _read_message_pages(
        self,
        page: Page,
        token: str,
        conversation_id: str,
        cursor: datetime,
        after: str,
        events: list[Event],
        times: list[datetime],
    ) -> None:
        """Walk older messages of one conversation until the cursor is reached."""
        path = f"{conversation_id}/messages"
        pages = 0
        while True:
            if pages >= self._max_pages:
                logger.warning(
                    "page %s: stopped after %d message pages for conversation %s",
                    page.id,
                    pages,
                    conversation_id,
                )
                return
            params = {
                "fields": MESSAGE_FIELDS,
                "limit": str(PAGE_LIMIT),
                "after": after,
            }
            body = await self._graph.get(path, token, params)
            pages += 1
            older_seen = False
            for raw in _as_list(body.get("data")):
                when = _message_time(raw)
                if when is None:
                    continue
                times.append(when)
                if when < cursor:
                    older_seen = True
                    continue
                event = _event_or_none(page, conversation_id, raw)
                if event is not None and event.sender_id != page.id:
                    events.append(event)
            if older_seen:
                return
            paging = body.get("paging")
            following = _after_cursor(paging)
            if not _has_next(paging) or following is None:
                return
            after = following


__all__ = ["MESSAGE_FIELDS", "MessengerSource", "parse_graph_time"]

