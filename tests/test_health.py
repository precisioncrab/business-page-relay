"""Tests for health alerts.

The clock is injected, but the store stamps a problem with the real time, so the
fake clock starts at the real "now" and is advanced from there.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from business_page_relay.events import Event
from business_page_relay.health import Health
from business_page_relay.routes import RouteError
from business_page_relay.store import SeenStore


class Clock:
    """A clock the test can move forward."""

    def __init__(self) -> None:
        self.now = datetime.now(timezone.utc)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: int) -> None:
        self.now += timedelta(seconds=seconds)


class AlertRoute:
    """A Route that records alert texts, or refuses them."""

    def __init__(self, name: str, error: RouteError | None = None) -> None:
        self.name = name
        self.error = error
        self.texts: list[str] = []

    async def send(self, event: Event) -> None:
        raise AssertionError("health sends no events")

    async def send_alert(self, text: str) -> None:
        if self.error is not None:
            raise self.error
        self.texts.append(text)


BROKEN = "token:100000000000001:messenger"


def test_an_immediate_problem_is_announced_once(tmp_path: Path) -> None:
    """Test 9: a broken token alerts the first time, and never again."""
    store = SeenStore(tmp_path / "relay.db")
    route = AlertRoute("discord_farm")
    health = Health(store, [route], Clock())

    asyncio.run(health.problem(BROKEN, "the token is broken", immediate=True))
    asyncio.run(health.problem(BROKEN, "the token is broken", immediate=True))

    assert route.texts == ["the token is broken"]
    since, sent = store.problem(BROKEN)
    assert sent is True
    assert since <= datetime.now(timezone.utc)
    store.close()


def test_a_transient_problem_waits_for_the_grace_period(tmp_path: Path) -> None:
    """Test 10: nothing at ten minutes, an alert just after fifteen."""
    store = SeenStore(tmp_path / "relay.db")
    clock = Clock()
    route = AlertRoute("discord_farm")
    health = Health(store, [route], clock)

    asyncio.run(health.problem("meta:100000000000001:messenger", "slow", False))
    clock.advance(600)
    asyncio.run(health.problem("meta:100000000000001:messenger", "slow", False))

    assert route.texts == []

    clock.advance(301)
    asyncio.run(health.problem("meta:100000000000001:messenger", "slow", False))

    assert route.texts == ["slow"]
    store.close()


def test_works_again_only_after_an_announced_problem(tmp_path: Path) -> None:
    """Test 11: a problem nobody heard about ends silently."""
    store = SeenStore(tmp_path / "relay.db")
    route = AlertRoute("discord_farm")
    health = Health(store, [route], Clock())

    asyncio.run(health.ok("meta:100000000000001:messenger", "works again"))
    asyncio.run(
        health.problem("meta:100000000000001:messenger", "slow", immediate=False)
    )
    asyncio.run(health.ok("meta:100000000000001:messenger", "works again"))

    assert route.texts == []

    asyncio.run(health.problem(BROKEN, "the token is broken", immediate=True))
    asyncio.run(health.ok(BROKEN, "the token works again"))
    asyncio.run(health.ok(BROKEN, "the token works again"))

    assert route.texts == ["the token is broken", "the token works again"]
    assert store.problem(BROKEN) is None
    store.close()


def test_an_alert_route_failure_is_logged_and_retried(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Test 12: a broken alert route never raises into the caller."""
    caplog.set_level(logging.DEBUG)
    store = SeenStore(tmp_path / "relay.db")
    route = AlertRoute(
        "discord_farm",
        error=RouteError("route 'discord_farm': Discord answered HTTP 404", "route"),
    )
    health = Health(store, [route], Clock())

    asyncio.run(health.problem(BROKEN, "the token is broken", immediate=True))

    assert route.texts == []
    since, sent = store.problem(BROKEN)
    assert sent is False
    assert any(
        "alert route discord_farm failed" in record.getMessage()
        for record in caplog.records
    )

    route.error = None
    asyncio.run(health.problem(BROKEN, "the token is broken", immediate=True))

    assert route.texts == ["the token is broken"]
    assert store.problem(BROKEN) == (since, True)
    store.close()


def test_a_sent_alert_survives_a_restart(tmp_path: Path) -> None:
    """Test 13: the new process does not repeat an alert the old one sent."""
    path = tmp_path / "relay.db"
    first = AlertRoute("discord_farm")
    with SeenStore(path) as store:
        asyncio.run(
            Health(store, [first], Clock()).problem(BROKEN, "broken", immediate=True)
        )
    assert first.texts == ["broken"]

    second = AlertRoute("discord_farm")
    with SeenStore(path) as store:
        asyncio.run(
            Health(store, [second], Clock()).problem(BROKEN, "broken", immediate=True)
        )

    assert second.texts == []


def test_the_grace_is_measured_with_the_injected_clock(tmp_path: Path) -> None:
    """Review fix: the problem is stamped with Health's clock, not the real one."""
    clock = Clock()
    clock.now = datetime(2020, 1, 1, tzinfo=timezone.utc)
    store = SeenStore(tmp_path / "relay.db")
    route = AlertRoute("discord_farm")
    health = Health(store, [route], clock)

    asyncio.run(health.problem(BROKEN, "broken", immediate=False))
    clock.advance(901)
    asyncio.run(health.problem(BROKEN, "broken", immediate=False))

    assert route.texts == ["broken"]
    store.close()
