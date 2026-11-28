"""Tests for the run loop: scheduling, backoff, health and the heartbeat.

The clock and the sleep are injected, so 35 fake minutes pass in no time. One
MockTransport answers both Graph and Discord and records the fake time of every
call, so the schedule is checked exactly.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from business_page_relay.config import RelayConfig
from business_page_relay.routes.discord import ALERT_HEADER
from business_page_relay.runner import run_forever
from business_page_relay.sources.messenger import MessengerSource
from business_page_relay.store import SeenStore

TOKEN_ENV = "PAGE_TOKEN_EXAMPLE_FARM"
SHOP_TOKEN_ENV = "PAGE_TOKEN_OTHER_SHOP"
PAGE_TOKEN = "PAGE-SECRET"
SHOP_TOKEN = "OTHER-SECRET"
WEBHOOK_ENV = "DISCORD_WEBHOOK_FARM"
WEBHOOK_URL = "https://discord.example/api/webhooks/1/SECRET-TOKEN"
ALERT_WEBHOOK_ENV = "DISCORD_WEBHOOK_ALERTS"
ALERT_WEBHOOK_URL = "https://discord.example/api/webhooks/2/ALERT-TOKEN"
FARM = "100000000000001"
SHOP = "100000000000002"
CURSOR = "2026-11-27T09:00:00+00:00"
AT_CURSOR = "2026-11-27T09:02:00+00:00"

ENVIRON = {
    TOKEN_ENV: PAGE_TOKEN,
    SHOP_TOKEN_ENV: SHOP_TOKEN,
    WEBHOOK_ENV: WEBHOOK_URL,
    ALERT_WEBHOOK_ENV: ALERT_WEBHOOK_URL,
}

Reply = Callable[[], httpx.Response]


def page(page_id: str, name: str, token_env: str) -> dict[str, Any]:
    return {
        "id": page_id,
        "name": name,
        "token_env": token_env,
        "sources": ["messenger"],
        "routes": ["discord_farm"],
    }


def farm_page() -> dict[str, Any]:
    return page(FARM, "Example Farm", TOKEN_ENV)


def shop_page() -> dict[str, Any]:
    return page(SHOP, "Other Shop", SHOP_TOKEN_ENV)


def make_config(
    pages: list[dict[str, Any]] | None = None, interval: int = 60
) -> RelayConfig:
    """A config whose one Discord route takes both messages and alerts."""
    return RelayConfig.model_validate(
        {
            "graph_api_version": "v26.0",
            "poll_interval_seconds": interval,
            "pages": [farm_page()] if pages is None else pages,
            "routes": {
                "discord_farm": {"type": "discord", "webhook_env": WEBHOOK_ENV}
            },
            "alerts": {"routes": ["discord_farm"]},
        }
    )


def config_with_alert_route() -> RelayConfig:
    """Messages go to discord_farm, alerts to a separate discord_alerts."""
    return RelayConfig.model_validate(
        {
            "graph_api_version": "v26.0",
            "poll_interval_seconds": 60,
            "pages": [farm_page()],
            "routes": {
                "discord_farm": {"type": "discord", "webhook_env": WEBHOOK_ENV},
                "discord_alerts": {
                    "type": "discord",
                    "webhook_env": ALERT_WEBHOOK_ENV,
                },
            },
            "alerts": {"routes": ["discord_alerts"]},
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


def replies(body: Any) -> Reply:
    """A 200 with that JSON body."""
    return lambda: httpx.Response(200, json=body)


def status_only(status: int) -> Reply:
    """A status with no body: 5xx is transient, any other error is plain."""
    return lambda: httpx.Response(status)


def graph_error(status: int, code: int) -> Reply:
    """A Graph error body, as Meta sends one."""
    body = {
        "error": {
            "message": "Error validating access token: Session has expired.",
            "type": "OAuthException",
            "code": code,
            "error_subcode": 463,
            "fbtrace_id": "AbCdEf123",
        }
    }
    return lambda: httpx.Response(status, json=body)



def plain(text: str) -> str:
    """Undo the markdown escapes that format_alert adds, to compare with the text."""
    return text.replace("\\", "")


class Clock:
    """A clock the fake sleep moves forward."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now


class RecordingStore(SeenStore):
    """A store that remembers every prune call."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.prunes: list[int] = []

    def prune(self, older_than_days: int = 90) -> int:
        self.prunes.append(older_than_days)
        return super().prune(older_than_days)


class Harness:
    """Fake time, one store, one heartbeat path, one MockTransport."""

    def __init__(self, tmp_path: Path) -> None:
        self.clock = Clock()
        self.store = RecordingStore(tmp_path / "relay.db")
        self.heartbeat = tmp_path / "state" / "heartbeat"
        self.graph: dict[str, Reply] = {}
        self.discord_status = 200
        self.alert_route_status = 200  # the separate alerts webhook, if used
        self.polled: list[tuple[str, datetime]] = []
        self.posts: list[tuple[datetime, dict[str, Any]]] = []
        self.sleeps: list[float] = []
        self.stop_on_sleep: asyncio.Event | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "graph.facebook.com":
            page_id = request.url.path.split("/v26.0/", 1)[-1].split("/", 1)[0]
            self.polled.append((page_id, self.clock.now))
            reply = self.graph.get(page_id)
            return replies(inbox())() if reply is None else reply()
        assert request.url.host == "discord.example"
        self.posts.append((self.clock.now, json.loads(request.content)))
        if request.url.path.startswith("/api/webhooks/2/"):
            return httpx.Response(self.alert_route_status)
        return httpx.Response(self.discord_status)

    async def sleep(self, seconds: float) -> None:
        """Move fake time forward instead of waiting."""
        self.sleeps.append(seconds)
        self.clock.now += timedelta(seconds=seconds)
        if self.stop_on_sleep is not None:
            self.stop_on_sleep.set()

    def seed_cursor(self, page_id: str = FARM) -> None:
        self.store.set_cursor(page_id, "messenger", CURSOR)

    def cursor(self, page_id: str = FARM) -> str | None:
        return self.store.get_cursor(page_id, "messenger")

    def run(
        self,
        config: RelayConfig,
        *,
        max_cycles: int | None = 1,
        stop: asyncio.Event | None = None,
    ) -> None:
        async def main() -> None:
            transport = httpx.MockTransport(self.handler)
            async with httpx.AsyncClient(transport=transport) as client:
                await run_forever(
                    config,
                    ENVIRON,
                    self.store,
                    client,
                    clock=self.clock,
                    sleep=self.sleep,
                    stop=stop,
                    max_cycles=max_cycles,
                    heartbeat_path=self.heartbeat,
                )

        asyncio.run(main())

    def alert_texts(self) -> list[str]:
        return [
            post["content"]
            for _, post in self.posts
            if post["content"].startswith(ALERT_HEADER)
        ]

    def message_texts(self) -> list[str]:
        return [
            post["content"]
            for _, post in self.posts
            if not post["content"].startswith(ALERT_HEADER)
        ]

    def alert_times(self) -> list[datetime]:
        return [
            when
            for when, post in self.posts
            if post["content"].startswith(ALERT_HEADER)
        ]


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[Callable[[], Harness]]:
    """A factory that closes every store it made, even when a test fails."""
    made: list[Harness] = []

    def factory() -> Harness:
        item = Harness(tmp_path)
        made.append(item)
        return item

    yield factory
    for item in made:
        item.store.close()


def test_two_cycles_poll_sixty_seconds_apart_and_write_the_heartbeat(
    harness: Callable[[], Harness],
) -> None:
    """Test 14: a healthy Page is polled each interval; the heartbeat follows."""
    h = harness()
    start = h.clock.now

    h.run(make_config(), max_cycles=2)

    assert [page_id for page_id, _ in h.polled] == [FARM, FARM]
    assert h.polled[1][1] - h.polled[0][1] == timedelta(seconds=60)
    assert h.sleeps == [60.0]
    assert h.clock.now - start == timedelta(seconds=60)
    assert h.heartbeat.read_text(encoding="utf-8") == h.clock.now.isoformat()
    assert h.alert_texts() == []


def test_a_broken_token_alerts_once_and_a_fixed_one_says_works_again(
    harness: Callable[[], Harness],
) -> None:
    """Test 15: code 190 alerts at once, retries at 900 s, then closes the alert."""
    h = harness()
    h.graph[FARM] = graph_error(400, 190)

    # The loop wakes every 60 s for the heartbeat; cycle 16 (900 s) is the retry.
    h.run(make_config(), max_cycles=16)

    # The retry fails again and says nothing new.
    assert len(h.polled) == 2
    assert h.polled[1][1] - h.polled[0][1] == timedelta(seconds=900)
    assert h.cursor() is None
    alerts = h.alert_texts()
    assert len(alerts) == 1
    assert "Token for page 'Example Farm' stopped working (messenger)" in alerts[0]
    assert "GraphAuthError" in alerts[0]
    assert 'Renew it: README, "Renewing a token".' in alerts[0]

    h.graph[FARM] = replies(inbox())

    h.run(make_config(), max_cycles=1)

    assert len(h.polled) == 3
    alerts = h.alert_texts()
    assert len(alerts) == 2
    assert "Token for page 'Example Farm' works again (messenger)." in alerts[1]


def test_a_meta_outage_backs_off_and_alerts_after_fifteen_minutes(
    harness: Callable[[], Harness],
) -> None:
    """Test 16: polls at 0, 120, 360, 840 and 1740 s; one alert, at 1740 s."""
    h = harness()
    start = h.clock.now
    h.graph[FARM] = status_only(503)

    # One cycle per 60 s wake-up: 0 to 1740 s is 30 cycles.
    h.run(make_config(), max_cycles=30)

    offsets = [int((when - start).total_seconds()) for _, when in h.polled]
    assert offsets == [0, 120, 360, 840, 1740]
    assert h.sleeps == [60.0] * 29
    assert h.cursor() is None

    alerts = h.alert_texts()
    assert len(alerts) == 1
    assert "Meta has failed for page 'Example Farm' (messenger)" in alerts[0]
    assert "for over 15 minutes" in alerts[0]
    assert "GraphTransientError" in alerts[0]
    assert h.alert_times() == [start + timedelta(seconds=1740)]


def test_a_broken_discord_route_keeps_the_loop_alive(
    harness: Callable[[], Harness],
) -> None:
    """Test 17: the alert route is that route too, so its alert cannot go out."""
    h = harness()
    h.graph[FARM] = replies(
        inbox(message("m_100000000000020", AT_CURSOR, "Do you have eggs?"))
    )
    h.seed_cursor()
    h.discord_status = 404

    h.run(make_config(), max_cycles=2)

    assert len(h.polled) == 2
    assert h.cursor() == CURSOR
    assert not h.store.delivered("messenger:m_100000000000020", "discord_farm")
    problem = h.store.problem("route:discord_farm")
    assert problem is not None
    assert problem[1] is False  # it was tried, and could not go out
    # Two refused messages and two refused alerts, one pair per cycle.
    assert len(h.posts) == 4
    alerts = h.alert_texts()
    assert len(alerts) == 2
    assert "Route 'discord_farm' is broken" in plain(alerts[0])

    h.discord_status = 200
    h.run(make_config(), max_cycles=1)

    assert h.store.delivered("messenger:m_100000000000020", "discord_farm") is True
    assert h.cursor() == AT_CURSOR
    assert h.store.problem("route:discord_farm") is None
    # Nobody heard about the outage, so no "works again" note is due.
    assert len(h.alert_texts()) == 2


def test_a_skipped_message_does_not_close_a_broken_route(
    harness: Callable[[], Harness],
) -> None:
    """Review fix: a message delivered earlier is skipped, not proof the route works.

    The first message reached the route before; the second gets a 404. The source
    returns both again on every pass (the cursor cannot move), so counting the
    skip as "the route worked" would send "broken" and "works again" every minute.
    """
    h = harness()
    h.graph[FARM] = replies(
        inbox(
            message("m_100000000000020", AT_CURSOR, "Do you have eggs?"),
            message("m_100000000000021", "2026-11-27T09:03:00+00:00", "Any milk?"),
        )
    )
    h.seed_cursor()
    h.store.mark_delivered("messenger:m_100000000000020", "discord_farm", FARM)
    h.discord_status = 404

    h.run(config_with_alert_route(), max_cycles=3)

    alerts = [plain(text) for text in h.alert_texts()]
    assert len(alerts) == 1
    assert "Route 'discord_farm' is broken" in alerts[0]
    problem = h.store.problem("route:discord_farm")
    assert problem is not None
    assert problem[1] is True

    h.discord_status = 200
    h.run(config_with_alert_route(), max_cycles=1)

    alerts = [plain(text) for text in h.alert_texts()]
    assert len(alerts) == 2
    assert "Route 'discord_farm' works again." in alerts[1]
    assert h.store.problem("route:discord_farm") is None


def test_the_heartbeat_stays_fresh_while_every_source_waits(
    harness: Callable[[], Harness],
) -> None:
    """Review fix: a 900 s token wait must not let the heartbeat go stale.

    ``health`` fails after 3 * interval + 60 s, so the loop wakes at least once
    per poll interval to refresh the file even when nothing is due.
    """
    h = harness()
    h.graph[FARM] = graph_error(400, 190)

    h.run(make_config(), max_cycles=5)

    assert len(h.polled) == 1
    assert max(h.sleeps) <= 60.0
    stamp = datetime.fromisoformat(h.heartbeat.read_text(encoding="utf-8"))
    assert stamp == h.clock.now


def test_one_broken_page_does_not_stop_the_other(
    harness: Callable[[], Harness],
) -> None:
    """Test 18: the Shop is still polled and posted while the Farm's token is dead."""
    h = harness()
    h.graph[FARM] = graph_error(400, 190)
    h.graph[SHOP] = replies(
        inbox(message("m_100000000000030", AT_CURSOR, "Are you open?"))
    )
    h.seed_cursor(SHOP)

    h.run(make_config([farm_page(), shop_page()]), max_cycles=2)

    assert [page_id for page_id, _ in h.polled] == [FARM, SHOP, SHOP]
    texts = h.message_texts()
    assert len(texts) == 1
    assert "Other Shop" in texts[0]
    assert "Are you open?" in texts[0]
    assert len(h.alert_texts()) == 1



def test_a_crashing_source_is_logged_and_the_others_still_poll(
    harness: Callable[[], Harness],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Test 19: RuntimeError in one poll is logged by class, and the loop goes on."""
    caplog.set_level(logging.DEBUG)
    h = harness()
    h.graph[SHOP] = replies(
        inbox(message("m_100000000000030", AT_CURSOR, "Are you open?"))
    )
    h.seed_cursor(SHOP)
    real_poll = MessengerSource.poll

    async def crash(self: MessengerSource, page: Any, store: Any) -> Any:
        if page.id == FARM:
            raise RuntimeError("a detail nobody may log")
        return await real_poll(self, page, store)

    monkeypatch.setattr(MessengerSource, "poll", crash)

    h.run(make_config([farm_page(), shop_page()]), max_cycles=1)

    texts = h.message_texts()
    assert len(texts) == 1
    assert "Other Shop" in texts[0]
    lines = [record.getMessage() for record in caplog.records]
    assert any(
        f"page {FARM}: source messenger crashed: RuntimeError" in line for line in lines
    )
    for line in lines:
        assert "a detail nobody may log" not in line
    assert h.cursor(FARM) is None
    assert h.alert_texts() == []


def test_prune_runs_at_startup_and_once_a_day(
    harness: Callable[[], Harness],
) -> None:
    """Test 20: 25 hourly cycles give exactly two prune calls, not 25."""
    h = harness()

    h.run(make_config(interval=3600), max_cycles=25)

    assert h.store.prunes == [90, 90]
    assert len(h.polled) == 25


def test_stop_from_a_sleep_ends_the_loop_cleanly(
    harness: Callable[[], Harness],
) -> None:
    """Test 21: a stop set while sleeping ends the run with no exception."""
    h = harness()
    stop = asyncio.Event()
    h.stop_on_sleep = stop

    h.run(make_config(), max_cycles=None, stop=stop)

    assert stop.is_set()
    assert len(h.polled) == 1
    assert h.sleeps == [60.0]


def test_logs_never_carry_customer_text_or_a_secret(
    harness: Callable[[], Harness], caplog: pytest.LogCaptureFixture
) -> None:
    """Test 22: a token failure and a broken route, then the whole log is searched."""
    caplog.set_level(logging.DEBUG)
    quiet = ("httpx", "httpcore")
    previous = {name: logging.getLogger(name).level for name in quiet}
    for name in quiet:
        logging.getLogger(name).setLevel(logging.WARNING)
    h = harness()
    try:
        h.graph[FARM] = graph_error(400, 190)
        h.run(make_config(), max_cycles=1)

        h.clock.now += timedelta(seconds=900)
        h.graph[FARM] = replies(
            inbox(message("m_100000000000020", AT_CURSOR, "Do you have eggs?"))
        )
        h.seed_cursor()
        h.discord_status = 404
        h.run(make_config(), max_cycles=1)
    finally:
        for name, level in previous.items():
            logging.getLogger(name).setLevel(level)

    lines = [record.getMessage() for record in caplog.records]
    assert any("route discord_farm failed" in line for line in lines)
    assert any("alert route discord_farm failed" in line for line in lines)
    for line in lines:
        assert "Test Customer" not in line
        assert "Do you have eggs" not in line
        assert PAGE_TOKEN not in line
        assert SHOP_TOKEN not in line
        assert "SECRET-TOKEN" not in line

