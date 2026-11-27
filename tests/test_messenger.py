"""Tests for the Messenger source.

Every fixture is hand-written from Meta's documentation, with scrubbed example
data. No network: requests go through ``httpx.MockTransport`` and are routed on
the request path and the ``after`` parameter.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from business_page_relay.config import ConfigError, Page
from business_page_relay.events import Attachment, Event
from business_page_relay.graph import GraphClient
from business_page_relay.sources import PollResult
from business_page_relay.sources.messenger import MessengerSource, parse_graph_time
from business_page_relay.store import SeenStore

TOKEN_ENV = "PAGE_TOKEN_EXAMPLE_FARM"
PAGE_TOKEN = "PAGE-SECRET"
PAGE_ID = "100000000000001"
CURSOR = "2026-11-27T09:00:00+00:00"
INBOX_LINK = (
    "https://business.facebook.com/latest/inbox/all?asset_id=100000000000001"
)
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "graph"
CONVERSATIONS = f"{PAGE_ID}/conversations"

PAGE = Page(
    id=PAGE_ID,
    name="Example Farm",
    token_env=TOKEN_ENV,
    sources=["messenger"],
    routes=["discord_farm"],
)

Handler = Callable[[httpx.Request], httpx.Response]


def load(name: str) -> Any:
    """One hand-written Graph fixture."""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def respond(pages: Mapping[tuple[str, str | None], Any]) -> Handler:
    """Answer by (path, after); any other request fails the test."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/v26.0/", 1)[-1]
        key = (path, request.url.params.get("after"))
        if key not in pages:
            raise AssertionError(f"unexpected Graph request {key}")
        return httpx.Response(200, json=pages[key])

    return handler


@dataclass
class Run:
    """One poll, what it saw, and the store's cursor before and after."""

    result: PollResult
    requests: list[httpx.Request]
    cursor_before: str | None
    cursor_after: str | None


def poll(
    handler: Handler,
    tmp_path: Path,
    *,
    cursor: str | None = None,
    backfill: int = 0,
    max_pages: int = 10,
    environ: Mapping[str, str] | None = None,
) -> Run:
    """Poll Example Farm once through a MockTransport and close the store."""
    store = SeenStore(tmp_path / "relay.db")
    if cursor is not None:
        store.set_cursor(PAGE_ID, "messenger", cursor)
    before = store.get_cursor(PAGE_ID, "messenger")
    requests: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    async def go() -> PollResult:
        transport = httpx.MockTransport(record)
        async with httpx.AsyncClient(transport=transport) as client:
            source = MessengerSource(
                GraphClient("v26.0", client),
                {TOKEN_ENV: PAGE_TOKEN} if environ is None else environ,
                backfill=backfill,
                max_pages=max_pages,
            )
            return await source.poll(PAGE, store)

    try:
        result = asyncio.run(go())
    finally:
        # Close even when the poll raised, or the database file stays locked.
        after = store.get_cursor(PAGE_ID, "messenger")
        store.close()
    return Run(result, requests, before, after)


def message(
    event_id: str,
    created_time: str,
    sender_id: str = "100000000000004",
    sender_name: str = "Test Customer",
    text: str = "Do you have eggs?",
) -> dict[str, Any]:
    """One Graph message object."""
    return {
        "id": event_id,
        "created_time": created_time,
        "from": {"id": sender_id, "name": sender_name},
        "message": text,
    }


def conversation(
    conversation_id: str,
    updated_time: str,
    messages: list[dict[str, Any]],
    paging: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One Graph conversation object."""
    body: dict[str, Any] = {"id": conversation_id, "updated_time": updated_time}
    body["messages"] = {"data": messages}
    if paging is not None:
        body["messages"]["paging"] = paging
    return body


def test_parse_graph_time_returns_utc() -> None:
    """Test 5: both documented offsets give the same UTC instant."""
    expected = datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc)

    assert parse_graph_time("2026-11-27T09:00:00+0000") == expected
    assert parse_graph_time("2026-11-27T04:00:00-0500") == expected
    assert parse_graph_time("2026-11-27T04:00:00-0500").tzinfo is timezone.utc


def test_first_run_sends_nothing_and_marks_the_newest_time(tmp_path: Path) -> None:
    """Test 6: no cursor, no events, one request, cursor at the newest message."""
    handler = respond({(CONVERSATIONS, None): load("conversations.json")})

    run = poll(handler, tmp_path)

    assert run.result.events == ()
    assert run.result.cursor == "2026-11-27T09:05:00+00:00"
    assert run.cursor_before is None
    assert len(run.requests) == 1
    assert run.requests[0].url.params["platform"] == "messenger"
    assert run.requests[0].url.params["limit"] == "25"
    assert "messages.limit(25)" in run.requests[0].url.params["fields"]


def test_first_run_with_an_empty_inbox_marks_now(tmp_path: Path) -> None:
    """Test 7: nothing to read, so the cursor is the current time."""
    handler = respond({(CONVERSATIONS, None): load("conversations_empty.json")})

    run = poll(handler, tmp_path)

    assert run.result.events == ()
    assert run.result.cursor is not None
    marked = datetime.fromisoformat(run.result.cursor)
    assert marked.tzinfo is not None
    assert abs(marked - datetime.now(timezone.utc)) < timedelta(seconds=5)


def test_first_run_backfill_takes_the_newest_customer_message(tmp_path: Path) -> None:
    """Test 8: one backfill event, the customer's, never the Page's reply."""
    handler = respond({(CONVERSATIONS, None): load("conversations.json")})

    run = poll(handler, tmp_path, backfill=1)

    assert len(run.result.events) == 1
    event = run.result.events[0]
    assert event.event_id == "m_100000000000020"
    assert event.sender_id == "100000000000004"
    assert event.text == "Do you have eggs?"
    assert run.result.cursor == "2026-11-27T09:05:00+00:00"


def test_normal_poll_returns_new_customer_messages_only(tmp_path: Path) -> None:
    """Test 9: the 09:03 message counts, the Page's 09:05 reply does not."""
    handler = respond({(CONVERSATIONS, None): load("conversations_new.json")})

    run = poll(handler, tmp_path, cursor=CURSOR)

    assert len(run.result.events) == 1
    event = run.result.events[0]
    assert event.event_id == "m_100000000000022"
    assert event.text == "Are you open on Saturday?"
    assert run.result.cursor == "2026-11-27T09:05:00+00:00"
    assert len(run.requests) == 1


def test_message_exactly_at_the_cursor_is_returned(tmp_path: Path) -> None:
    """Test 10: the same second can hold a new message, so it is at or after."""
    handler = respond({(CONVERSATIONS, None): load("conversations_at_cursor.json")})

    run = poll(handler, tmp_path, cursor=CURSOR)

    assert [event.event_id for event in run.result.events] == ["m_100000000000020"]
    assert run.result.cursor == CURSOR


def test_a_conversation_older_than_the_cursor_stops_the_walk(tmp_path: Path) -> None:
    """Test 11: page 1 offers a next page, but its conversation is old."""
    handler = respond({(CONVERSATIONS, None): load("conversations_old.json")})

    run = poll(handler, tmp_path, cursor=CURSOR)

    assert run.result.events == ()
    assert len(run.requests) == 1
    assert run.result.cursor == CURSOR


def test_conversation_paging_repeats_the_request_with_after(tmp_path: Path) -> None:
    """Test 12: page 2 is fetched by after, never by following paging.next."""
    page_one = {
        "data": [
            conversation(
                "t_100000000000010",
                "2026-11-27T09:05:00+0000",
                [message("m_100000000000023", "2026-11-27T09:03:00+0000")],
            )
        ],
        "paging": {
            "cursors": {"before": "QVFI3", "after": "QVFI4"},
            "next": (
                "https://graph.facebook.com/v26.0/100000000000001"
                "/conversations?after=QVFI4&access_token=LEAK"
            ),
        },
    }
    page_two = {
        "data": [
            conversation(
                "t_100000000000012",
                "2026-11-27T09:01:00+0000",
                [message("m_100000000000024", "2026-11-27T09:01:00+0000")],
            )
        ]
    }
    handler = respond(
        {
            (CONVERSATIONS, None): page_one,
            (CONVERSATIONS, "QVFI4"): page_two,
        }
    )

    run = poll(handler, tmp_path, cursor=CURSOR)

    assert [event.event_id for event in run.result.events] == [
        "m_100000000000024",
        "m_100000000000023",
    ]
    assert len(run.requests) == 2
    second = run.requests[1]
    assert second.url.params["after"] == "QVFI4"
    assert "access_token" not in str(second.url)
    assert "LEAK" not in str(second.url)


def test_a_crowded_new_conversation_reads_its_message_pages(tmp_path: Path) -> None:
    """Test 13: 25 inline messages all new, so the message edge is walked."""
    inline = [
        message(
            f"m_1000000000001{index:02d}",
            f"2026-11-27T09:00:{index:02d}+0000",
        )
        for index in range(25)
    ]
    page = {
        "data": [
            conversation(
                "t_100000000000010",
                "2026-11-27T09:05:00+0000",
                inline,
                paging={
                    "cursors": {"before": "QVFI1", "after": "QVFI2"},
                    "next": (
                        "https://graph.facebook.com/v26.0/t_100000000000010"
                        "/messages?after=QVFI2"
                    ),
                },
            )
        ]
    }
    older = {
        "data": [
            message("m_100000000000099", "2026-11-27T09:00:05+0000"),
            message("m_100000000000098", "2026-11-27T08:59:59+0000"),
        ]
    }
    handler = respond(
        {
            (CONVERSATIONS, None): page,
            ("t_100000000000010/messages", "QVFI2"): older,
        }
    )

    run = poll(handler, tmp_path, cursor=CURSOR)

    ids = [event.event_id for event in run.result.events]
    assert len(ids) == 26
    assert "m_100000000000099" in ids
    assert "m_100000000000098" not in ids
    assert [event.created_time for event in run.result.events] == sorted(
        event.created_time for event in run.result.events
    )
    edge = run.requests[1]
    assert edge.url.path.endswith("/t_100000000000010/messages")
    assert edge.url.params["after"] == "QVFI2"
    assert edge.url.params["limit"] == "25"
    assert edge.url.params["fields"].startswith("id,created_time,from,message")


def test_max_pages_stops_an_endless_inbox(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test 14: two pages, a warning, no exception."""
    conversations = [
        conversation(
            f"t_10000000000001{index}",
            "2026-11-27T09:05:00+0000",
            [message(f"m_10000000000002{index}", "2026-11-27T09:03:00+0000")],
        )
        for index in range(2)
    ]
    bodies = [
        {
            "data": [item],
            "paging": {
                "cursors": {"before": "QVFI3", "after": "QVFI4"},
                "next": "https://graph.facebook.com/v26.0/100000000000001/conversations",
            },
        }
        for item in conversations
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=bodies.pop(0))

    run = poll(handler, tmp_path, cursor=CURSOR, max_pages=2)

    assert len(run.requests) == 2
    assert [event.event_id for event in run.result.events] == [
        "m_100000000000020",
        "m_100000000000021",
    ]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert any(PAGE_ID in line and "2" in line for line in warnings)


def test_events_come_back_oldest_first(tmp_path: Path) -> None:
    """Test 15: two conversations, sorted by time across both."""
    page = {
        "data": [
            conversation(
                "t_100000000000010",
                "2026-11-27T09:05:00+0000",
                [message("m_100000000000023", "2026-11-27T09:03:00+0000")],
            ),
            conversation(
                "t_100000000000012",
                "2026-11-27T09:02:00+0000",
                [message("m_100000000000024", "2026-11-27T09:01:00+0000")],
            ),
        ]
    }
    handler = respond({(CONVERSATIONS, None): page})

    run = poll(handler, tmp_path, cursor=CURSOR)

    events: tuple[Event, ...] = run.result.events
    assert [event.event_id for event in events] == [
        "m_100000000000024",
        "m_100000000000023",
    ]
    assert [event.created_time for event in events] == sorted(
        event.created_time for event in events
    )


def test_attachment_kinds_and_an_empty_message(tmp_path: Path) -> None:
    """Test 16: image, video, audio, file, other, then the sticker last."""
    handler = respond(
        {(CONVERSATIONS, None): load("conversations_attachments.json")}
    )

    run = poll(handler, tmp_path, backfill=1)

    assert len(run.result.events) == 1
    event = run.result.events[0]
    assert event.attachments == (
        Attachment("image", "https://cdn.example/photo.jpg"),
        Attachment("video", "https://cdn.example/clip.mp4"),
        Attachment("audio", "https://cdn.example/voice.mp3"),
        Attachment("file", "https://cdn.example/price-list.pdf"),
        Attachment("other", None),
        Attachment("sticker", "https://cdn.example/sticker.png"),
    )
    assert event.text is None
    assert event.sender_name == "Unknown sender"
    assert event.sender_id == "100000000000004"
    assert event.thread_id == "t_100000000000010"
    assert event.created_time == datetime(
        2026, 11, 27, 9, 0, tzinfo=timezone.utc
    )


def test_every_event_names_the_page_and_the_inbox(tmp_path: Path) -> None:
    """Test 17: source, page and link are the same for every event."""
    handler = respond({(CONVERSATIONS, None): load("conversations.json")})

    run = poll(handler, tmp_path, backfill=5)

    assert len(run.result.events) == 2
    for event in run.result.events:
        assert event.source == "messenger"
        assert event.page_id == PAGE_ID
        assert event.page_name == "Example Farm"
        assert event.link == INBOX_LINK
        assert event.thread_id.startswith("t_")
        assert event.event_id.startswith("m_")


def test_a_missing_page_token_is_a_config_error(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test 18: named variable, no Graph call, no secret in the log."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without a token")

    with pytest.raises(ConfigError) as excinfo:
        poll(handler, tmp_path, environ={})

    message = str(excinfo.value)
    assert TOKEN_ENV in message
    assert "missing" in message
    assert "Example Farm" in message
    assert caplog.records == []


def test_poll_never_writes_the_cursor(tmp_path: Path) -> None:
    """Test 19: the source reports the new cursor but leaves the store alone."""
    handler = respond({(CONVERSATIONS, None): load("conversations_new.json")})

    run = poll(handler, tmp_path, cursor=CURSOR)

    assert run.cursor_before == CURSOR
    assert run.cursor_after == CURSOR
    assert run.result.cursor == "2026-11-27T09:05:00+00:00"


def test_a_bad_stored_cursor_is_a_config_error(tmp_path: Path) -> None:
    """A hand-edited cursor is refused with the Page named, not a crash."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected before the cursor is read")

    with pytest.raises(ConfigError) as excinfo:
        poll(handler, tmp_path, cursor="yesterday")

    assert "Example Farm" in str(excinfo.value)
    assert "cursor" in str(excinfo.value)


def test_a_blank_token_is_a_config_error(tmp_path: Path) -> None:
    """A whitespace-only token is as missing as an unset one."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected without a token")

    with pytest.raises(ConfigError):
        poll(handler, tmp_path, environ={TOKEN_ENV: "   "})



