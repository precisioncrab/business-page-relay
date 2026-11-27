"""Tests for one poll pass: sources, delivery, and when the cursor is saved.

Graph and Discord share one ``httpx.MockTransport``, routed by host, so the
store's retry behaviour is tested through the real delivery code.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from business_page_relay.config import RelayConfig
from business_page_relay.relay import PollSummary, poll_once
from business_page_relay.store import SeenStore

TOKEN_ENV = "PAGE_TOKEN_EXAMPLE_FARM"
PAGE_TOKEN = "PAGE-SECRET"
WEBHOOK_ENV = "DISCORD_WEBHOOK_FARM"
WEBHOOK_URL = "https://discord.example/api/webhooks/1/SECRET-TOKEN"
PAGE_ID = "100000000000001"
CURSOR = "2026-11-27T09:00:00+00:00"
CONVERSATIONS = f"{PAGE_ID}/conversations"

ENVIRON = {TOKEN_ENV: PAGE_TOKEN, WEBHOOK_ENV: WEBHOOK_URL}


def make_config(sources: list[str] | None = None) -> RelayConfig:
    """Example Farm with one Discord route."""
    return RelayConfig.model_validate(
        {
            "graph_api_version": "v26.0",
            "pages": [
                {
                    "id": PAGE_ID,
                    "name": "Example Farm",
                    "token_env": TOKEN_ENV,
                    "sources": sources or ["messenger"],
                    "routes": ["discord_farm"],
                }
            ],
            "routes": {
                "discord_farm": {"type": "discord", "webhook_env": WEBHOOK_ENV}
            },
        }
    )


def message(event_id: str, created_time: str, text: str) -> dict[str, Any]:
    """One Graph message from the customer."""
    return {
        "id": event_id,
        "created_time": created_time,
        "from": {"id": "100000000000004", "name": "Test Customer"},
        "message": text,
    }


def inbox(*messages: dict[str, Any]) -> dict[str, Any]:
    """One conversations page holding a single conversation."""
    return {
        "data": [
            {
                "id": "t_100000000000010",
                "updated_time": "2026-11-27T09:05:00+0000",
                "messages": {"data": list(messages)},
            }
        ]
    }


TWO_NEW = inbox(
    message("m_100000000000020", "2026-11-27T09:02:00+0000", "Do you have eggs?"),
    message("m_100000000000021", "2026-11-27T09:03:00+0000", "Any eggs today?"),
)


def graph_error_body(code: int) -> dict[str, Any]:
    """A Graph error body for one code."""
    return {
        "error": {
            "message": "Error validating access token: Session has expired.",
            "type": "OAuthException",
            "code": code,
            "error_subcode": 463,
            "fbtrace_id": "AbCdEf123",
        }
    }


class Harness:
    """One store and one MockTransport, reused across polls in a test."""

    def __init__(
        self,
        tmp_path: Path,
        graph_pages: dict[tuple[str, str | None], Any],
        *,
        discord_status: int = 200,
    ) -> None:
        self.store = SeenStore(tmp_path / "relay.db")
        self.pages = graph_pages
        self.discord_status = discord_status
        self.refuse: set[str] = set()  # message texts Discord rejects with 400
        self.requests: list[httpx.Request] = []
        self.posts: list[dict[str, Any]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "graph.facebook.com":
            key = (
                request.url.path.split("/v26.0/", 1)[-1],
                request.url.params.get("after"),
            )
            if key not in self.pages:
                raise AssertionError(f"unexpected Graph request {key}")
            return httpx.Response(200, json=self.pages[key])
        assert request.url.host == "discord.example"
        post = json.loads(request.content)
        self.posts.append(post)
        if any(text in post["content"] for text in self.refuse):
            return httpx.Response(400)
        return httpx.Response(self.discord_status)

    async def poll(self, config: RelayConfig, backfill: int = 0) -> PollSummary:
        transport = httpx.MockTransport(self.handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await poll_once(
                config, ENVIRON, self.store, client, backfill=backfill
            )

    def run(self, config: RelayConfig, backfill: int = 0) -> PollSummary:
        return asyncio.run(self.poll(config, backfill))

    def cursor(self) -> str | None:
        return self.store.get_cursor(PAGE_ID, "messenger")

    def graph_requests(self) -> list[httpx.Request]:
        return [
            item
            for item in self.requests
            if item.url.host == "graph.facebook.com"
        ]


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Callable[..., Harness]]:
    """A factory that closes every store it made, even when a test fails."""
    made: list[Harness] = []

    def factory(
        graph_pages: dict[tuple[str, str | None], Any] | None = None,
        **kwargs: Any,
    ) -> Harness:
        item = Harness(tmp_path, graph_pages or {}, **kwargs)
        made.append(item)
        return item

    yield factory
    for item in made:
        item.store.close()


def test_new_events_are_sent_oldest_first_and_the_cursor_is_saved(
    harness: Callable[..., Harness],
) -> None:
    """Test 20: two new customer messages, both sent, cursor saved."""
    h = harness({(CONVERSATIONS, None): TWO_NEW})
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)

    summary = h.run(make_config())

    assert summary == PollSummary(
        pages=1, new=2, sent=2, skipped=0, failed=0, errors=0
    )
    assert h.cursor() == "2026-11-27T09:03:00+00:00"
    assert len(h.graph_requests()) == 1
    assert len(h.posts) == 2
    assert "Do you have eggs?" in h.posts[0]["content"]
    assert "Any eggs today?" in h.posts[1]["content"]
    assert h.posts[0]["username"] == "Example Farm"
    assert h.posts[0]["allowed_mentions"] == {"parse": []}


def test_a_second_poll_posts_nothing_twice(
    harness: Callable[..., Harness],
) -> None:
    """Test 21: the at-cursor message comes back and is skipped, not resent."""
    h = harness({(CONVERSATIONS, None): TWO_NEW})
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)

    first = h.run(make_config())
    second = h.run(make_config())

    assert first.sent == 2
    assert second.sent == 0
    assert second.skipped == 1  # the 09:03 message sits exactly at the cursor
    assert second.failed == 0
    assert len(h.posts) == 2


def test_a_failed_delivery_keeps_the_cursor_and_is_retried(
    harness: Callable[..., Harness],
) -> None:
    """Test 22: HTTP 404 fails both, the cursor stays, the retry sends both."""
    h = harness({(CONVERSATIONS, None): TWO_NEW}, discord_status=404)
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)

    first = h.run(make_config())

    assert first.failed == 2
    assert first.sent == 0
    assert first.errors == 0
    assert h.cursor() == CURSOR

    h.discord_status = 200
    second = h.run(make_config())

    assert second.sent == 2
    assert second.failed == 0
    assert h.cursor() == "2026-11-27T09:03:00+00:00"
    assert len(h.posts) == 4  # two refused, then both accepted


def test_a_graph_error_is_counted_and_changes_nothing(
    harness: Callable[..., Harness],
) -> None:
    """Test 23: code 190 gives one error, no post, cursor unchanged."""
    h = harness({(CONVERSATIONS, None): graph_error_body(190)})
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)

    summary = h.run(make_config())

    assert summary == PollSummary(
        pages=1, new=0, sent=0, skipped=0, failed=0, errors=1
    )
    assert h.posts == []
    assert h.cursor() == CURSOR


def test_an_unimplemented_source_warns_once(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    """Test 24: messenger is polled, comments only warns."""
    h = harness({(CONVERSATIONS, None): TWO_NEW})
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)

    summary = h.run(make_config(sources=["messenger", "comments"]))

    assert summary.new == 2
    assert summary.sent == 2
    assert summary.errors == 0
    assert len(h.graph_requests()) == 1
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.WARNING
    ]
    assert len(warnings) == 1
    assert "comments" in warnings[0]
    assert PAGE_ID in warnings[0]


def test_logs_never_carry_customer_text_or_a_secret(
    harness: Callable[..., Harness], caplog: pytest.LogCaptureFixture
) -> None:
    """Test 25: at DEBUG, no line has names, text or a token."""
    caplog.set_level(logging.DEBUG)
    # The CLI quiets these two so a webhook URL never reaches a log file.
    quiet = ("httpx", "httpcore")
    previous = {name: logging.getLogger(name).level for name in quiet}
    for name in quiet:
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        h = harness({(CONVERSATIONS, None): TWO_NEW}, discord_status=404)
        h.store.set_cursor(PAGE_ID, "messenger", CURSOR)
        h.run(make_config())
        h.discord_status = 200
        h.run(make_config())
    finally:
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)

    messages = [record.getMessage() for record in caplog.records]
    assert any("route discord_farm failed" in line for line in messages)
    for line in messages:
        assert "Test Customer" not in line
        assert "Do you have eggs" not in line
        assert "Any eggs today" not in line
        assert PAGE_TOKEN not in line
        assert "SECRET-TOKEN" not in line


def test_a_message_refused_three_times_is_given_up_and_frees_the_cursor(
    harness: Callable[..., Harness],
) -> None:
    """A 400 on one message: failed twice, given up the third time, cursor moves."""
    h = harness({(CONVERSATIONS, None): TWO_NEW})
    h.store.set_cursor(PAGE_ID, "messenger", CURSOR)
    h.refuse = {"Do you have eggs?"}

    first = h.run(make_config())
    second = h.run(make_config())
    third = h.run(make_config())

    assert first == PollSummary(
        pages=1, new=2, sent=1, skipped=0, failed=1, errors=0, given_up=0
    )
    assert second.failed == 1
    assert second.given_up == 0
    assert third.failed == 0
    assert third.given_up == 1
    assert h.store.delivered("messenger:m_100000000000020", "discord_farm")
    assert h.cursor() == "2026-11-27T09:03:00+00:00"
    assert len(h.posts) == 4  # three refusals and one accepted message


