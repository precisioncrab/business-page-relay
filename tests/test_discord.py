"""Tests for the Discord route: message format and webhook sending.

No network: every request goes through ``httpx.MockTransport`` and every wait
goes through a fake sleep that records the delay.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest

from business_page_relay.events import Attachment, Event
from business_page_relay.routes import RouteError
from business_page_relay.routes.discord import (
    DiscordWebhook,
    escape_markdown,
    format_alert,
    format_event,
)

from conftest import WEBHOOK_URL, make_event

CUT_SUFFIX = "… (cut, open the inbox for the rest)"
INBOX_LINE = (
    "Open inbox: <https://business.facebook.com/latest/inbox/all"
    "?asset_id=100000000000001>"
)


class Recorder:
    """A MockTransport handler that replays scripted steps.

    A step is a ready ``httpx.Response`` or an exception to raise instead of
    answering. Every request is kept so a test can count and inspect them.
    """

    def __init__(self, steps: list[Any]) -> None:
        self.steps = list(steps)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def fake_sleep(waits: list[float]) -> Callable[[float], Awaitable[None]]:
    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    return sleep


def webhook_for(
    recorder: Recorder, waits: list[float], max_attempts: int = 3
) -> DiscordWebhook:
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    return DiscordWebhook(
        "discord_farm",
        WEBHOOK_URL,
        client,
        sleep=fake_sleep(waits),
        max_attempts=max_attempts,
    )


def assert_clean_error(error: RouteError) -> None:
    """The token is never in an error, and no traceback chain carries it."""
    assert "SECRET-TOKEN" not in str(error)
    assert error.__cause__ is None
    assert error.__suppress_context__ is True


def test_text_message_format() -> None:
    """Test 1: a plain text message, exactly."""
    message = format_event(make_event())

    assert message == (
        "**Example Farm** · Messenger\n"
        "**Test Customer:** Do you have eggs?\n"
        f"{INBOX_LINE}"
    )


def test_source_labels() -> None:
    """Test 2: known sources get their label, unknown ones their raw name."""
    assert "· Instagram DM" in format_event(make_event(source="instagram_dm"))
    assert "· Comment" in format_event(make_event(source="comments"))
    assert "· xyz" in format_event(make_event(source="xyz"))


def test_single_photo_without_text() -> None:
    """Test 3: no text, one image: "sent a photo" and a bare photo link."""
    event = make_event(
        text=None, attachments=(Attachment("image", "https://cdn.example/a.jpg"),)
    )

    lines = format_event(event).split("\n")

    assert lines[1].endswith("sent a photo")
    assert lines[2] == "Photo: https://cdn.example/a.jpg"


def test_two_attachments_without_text() -> None:
    """Test 4: a file with no link and a sticker with one."""
    event = make_event(
        text=None,
        attachments=(
            Attachment("file", None),
            Attachment("sticker", "https://cdn.example/s.png"),
        ),
    )

    lines = format_event(event).split("\n")

    assert lines[1].endswith("sent 2 attachments")
    assert "File (no link)" in lines
    assert any(line.startswith("Sticker: ") for line in lines)


def test_whitespace_only_text_without_attachments() -> None:
    """Test 5: whitespace is not a message."""
    assert "**Test Customer:** (empty message)" in format_event(
        make_event(text="   ")
    )


def test_markdown_is_escaped_but_mentions_are_left() -> None:
    """Test 6: customer markdown shows literally; mentions are controlled by JSON."""
    message = format_event(make_event(text="*bold* _x_ [a](b) @everyone"))

    assert "\\*bold\\*" in message
    assert "\\_x\\_" in message
    assert "\\[a\\]" in message
    assert "@everyone" in message


def test_urls_are_not_escaped() -> None:
    """Test 7: a link keeps its underscores and asterisk."""
    text = "see https://example.com/a_b*c"

    assert escape_markdown(text) == text
    assert text in format_event(make_event(text=text))
    # A run that does not start with http:// is not a URL, so it is escaped.
    assert escape_markdown("xhttps://example.com/a_b") == "xhttps://example.com/a\\_b"


def test_long_text_is_cut_with_a_pointer() -> None:
    """Test 8: 5000 characters are cut to fit, with lines 1 and 4 intact."""
    message = format_event(make_event(text="a" * 5000))
    lines = message.split("\n")

    assert len(message) <= 2000
    assert lines[0] == "**Example Farm** · Messenger"
    assert lines[-1] == INBOX_LINE
    assert lines[1].startswith("**Test Customer:** aaa")
    assert lines[1].endswith(CUT_SUFFIX)


def test_long_escaped_text_never_splits_an_escape() -> None:
    """Test 9: escaping doubles the text; the cut still fits and ends whole."""
    message = format_event(make_event(text="*" * 1500))
    text_part = message.split("\n")[1].split(CUT_SUFFIX)[0]
    # Drop the single space that separates the text from the cut marker.
    escapes = text_part.split("**Test Customer:** ", 1)[1].rstrip()

    assert len(message) <= 2000
    assert escapes
    assert escapes == "\\*" * (len(escapes) // 2)


def test_many_attachments_drop_lines_and_count_them() -> None:
    """Test 10: 300 long attachment lines, the rest counted in one line."""
    attachments = tuple(
        Attachment("image", f"https://cdn.example/{'p' * 60}/{index}.jpg")
        for index in range(300)
    )

    message = format_event(make_event(text=None, attachments=attachments))
    lines = message.split("\n")
    extra = re.search(r"^\+(\d+) more attachments$", message, re.MULTILINE)

    assert len(message) <= 2000
    assert extra is not None
    dropped = int(extra.group(1))
    assert dropped > 0
    assert dropped + (len(lines) - 4) == 300


def test_long_sender_name_is_cut_before_escaping() -> None:
    """Test 11: the sender name is cut to 100 characters first."""
    message = format_event(make_event(sender_name="x" * 300))

    assert "**" + "x" * 100 + ":**" in message
    assert "x" * 101 not in message



def test_send_posts_one_waiting_request() -> None:
    """Test 12: one POST with ?wait=true and the expected JSON."""
    recorder = Recorder([httpx.Response(204)])
    webhook = webhook_for(recorder, [])
    event = make_event()

    asyncio.run(webhook.send(event))

    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert str(request.url) == f"{WEBHOOK_URL}?wait=true"
    assert json.loads(request.content) == {
        "content": format_event(event),
        "username": "Example Farm",
        "allowed_mentions": {"parse": []},
    }


def test_page_name_with_discord_uses_the_generic_username() -> None:
    """Test 13: Discord does not allow "discord" in a webhook username."""
    recorder = Recorder([httpx.Response(204)])
    webhook = webhook_for(recorder, [])

    asyncio.run(webhook.send(make_event(page_name="Discord Test Farm")))

    assert json.loads(recorder.requests[0].content)["username"] == "Page Relay"


def test_rate_limit_body_retry_after() -> None:
    """Test 14: wait the body's retry_after, then send."""
    recorder = Recorder(
        [httpx.Response(429, json={"retry_after": 1.5}), httpx.Response(204)]
    )
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 2
    assert waits == [1.5]


def test_rate_limit_header_retry_after() -> None:
    """Test 15: a Retry-After header is used when the body has no retry_after."""
    recorder = Recorder(
        [httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(204)]
    )
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 2
    assert waits == [2.0]


def test_long_rate_limit_wait_fails_without_waiting() -> None:
    """Test 16: a wait over 60 seconds is an error, not a sleep."""
    recorder = Recorder([httpx.Response(429, json={"retry_after": 120})])
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 1
    assert waits == []
    assert_clean_error(excinfo.value)


def test_server_errors_back_off_then_succeed() -> None:
    """Test 17: 500, 500, 200 with waits of 1 and 2 seconds."""
    recorder = Recorder(
        [httpx.Response(500), httpx.Response(500), httpx.Response(204)]
    )
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 3
    assert waits == [1, 2]


def test_server_errors_give_up_after_three_attempts() -> None:
    """Test 18: three 500s raise RouteError."""
    recorder = Recorder([httpx.Response(500) for _ in range(3)])
    webhook = webhook_for(recorder, [])

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 3
    assert "HTTP 500" in str(excinfo.value)
    assert_clean_error(excinfo.value)


def test_missing_webhook_fails_at_once() -> None:
    """Test 19: a 404 (deleted webhook) is not retried."""
    recorder = Recorder([httpx.Response(404)])
    webhook = webhook_for(recorder, [])

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 1
    assert "404" in str(excinfo.value)
    assert_clean_error(excinfo.value)


def test_connect_error_is_retried() -> None:
    """Test 20: a connection error never reached Discord, so retry."""
    recorder = Recorder([httpx.ConnectError("no route"), httpx.Response(204)])
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 2
    assert waits == [1]


def test_read_timeout_is_not_retried() -> None:
    """Test 21: a read timeout may mean it was posted, so fail instead."""
    recorder = Recorder([httpx.ReadTimeout("slow")])
    waits: list[float] = []
    webhook = webhook_for(recorder, waits)

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert len(recorder.requests) == 1
    assert waits == []
    assert "ReadTimeout" in str(excinfo.value)
    assert_clean_error(excinfo.value)


@pytest.mark.parametrize(
    "steps",
    [
        [httpx.Response(429, json={"retry_after": 120})],
        [httpx.Response(500), httpx.Response(500), httpx.Response(500)],
        [httpx.Response(404)],
        [httpx.ReadTimeout("slow")],
    ],
    ids=["rate-limit", "server-error", "not-found", "read-timeout"],
)
def test_route_errors_hide_the_token_and_chain(steps: list[Any]) -> None:
    """Test 22: every RouteError hides the URL and chains no exception."""
    webhook = webhook_for(Recorder(steps), [])

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert_clean_error(excinfo.value)


def test_alert_uses_the_relay_username() -> None:
    """Test 23: alerts come from the relay, not from a Page."""
    recorder = Recorder([httpx.Response(204)])
    webhook = webhook_for(recorder, [])

    asyncio.run(webhook.send_alert("token failed for Example Farm"))

    payload = json.loads(recorder.requests[0].content)
    assert payload["content"].startswith("**Business Page Relay** · alert")
    assert payload["username"] == "Page Relay"
    assert payload["allowed_mentions"] == {"parse": []}



# Review additions (Claude, R3 review).


def test_webhook_url_with_a_query_keeps_it_and_adds_wait() -> None:
    """A forum-thread webhook URL already has ?thread_id=; both must survive."""
    recorder = Recorder([httpx.Response(204)])
    client = httpx.AsyncClient(transport=httpx.MockTransport(recorder))
    webhook = DiscordWebhook("discord_farm", f"{WEBHOOK_URL}?thread_id=7", client)

    asyncio.run(webhook.send(make_event()))

    url = recorder.requests[0].url
    assert url.params["thread_id"] == "7"
    assert url.params["wait"] == "true"
    assert url.path.endswith("/SECRET-TOKEN")


def test_page_name_with_clyde_uses_the_generic_username() -> None:
    recorder = Recorder([httpx.Response(204)])
    webhook = webhook_for(recorder, [])

    asyncio.run(webhook.send(make_event(page_name="Clyde Creek Farm")))

    assert json.loads(recorder.requests[0].content)["username"] == "Page Relay"


def test_emoji_text_fits_when_counted_as_utf16() -> None:
    """Emoji count twice in UTF-16; the message must fit that count too."""
    from business_page_relay.routes.discord import discord_len

    message = format_event(make_event(text="\U0001f95a" * 1500))

    assert discord_len(message) <= 2000
    assert message.endswith(INBOX_LINE)
    assert CUT_SUFFIX in message


def test_emoji_alert_fits_when_counted_as_utf16() -> None:
    from business_page_relay.routes.discord import discord_len

    assert discord_len(format_alert("\U0001f95a" * 1500)) <= 2000


# R4: every RouteError carries a kind, so the caller knows what to do about it.


@pytest.mark.parametrize(
    ("status", "kind"),
    [
        (400, "message"),
        (413, "message"),
        (401, "route"),
        (403, "route"),
        (404, "route"),
    ],
)
def test_a_client_error_carries_its_kind(status: int, kind: str) -> None:
    """Test 1a: a refused payload is the message's fault, not the route's."""
    webhook = webhook_for(Recorder([httpx.Response(status)]), [])

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert excinfo.value.kind == kind
    assert_clean_error(excinfo.value)


@pytest.mark.parametrize(
    "steps",
    [
        [httpx.Response(500) for _ in range(3)],
        [httpx.Response(429, json={"retry_after": 120})],
        [httpx.ConnectError("no route") for _ in range(3)],
        [httpx.ReadTimeout("slow")],
    ],
    ids=["server-error", "rate-limit", "connect-error", "read-timeout"],
)
def test_a_retryable_failure_carries_the_temporary_kind(steps: list[Any]) -> None:
    """Test 1b: 5xx, a long rate limit, no connection and a slow read are temporary."""
    webhook = webhook_for(Recorder(steps), [])

    with pytest.raises(RouteError) as excinfo:
        asyncio.run(webhook.send(make_event()))

    assert excinfo.value.kind == "temporary"

