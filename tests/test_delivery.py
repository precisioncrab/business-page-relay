"""Tests for route building and delivery.

No network: route objects either use a MockTransport that refuses to run or a
fake that records what it was asked to send.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path

import httpx
import pytest

from business_page_relay import cli
from business_page_relay.config import ConfigError, Page, RelayConfig, Settings, load_config
from business_page_relay.delivery import build_routes, deliver, routes_for_page
from business_page_relay.events import Event
from business_page_relay.routes import RouteError
from business_page_relay.routes.discord import DiscordWebhook
from business_page_relay.store import SeenStore

from conftest import WEBHOOK_URL, make_event

REPO_ROOT = Path(__file__).resolve().parents[1]

TELEGRAM_YAML = """\
pages:
  - id: "100000000000001"
    name: Example Farm
    token_env: PAGE_TOKEN_EXAMPLE_FARM
    sources: [messenger]
    routes: [telegram_alerts]
routes:
  telegram_alerts:
    type: telegram
    token_env: TELEGRAM_BOT_TOKEN
    chat_id: "100000000000002"
"""


class FakeRoute:
    """A Route that records the event keys it was sent."""

    def __init__(self, name: str, error: Exception | None = None) -> None:
        self.name = name
        self.error = error
        self.sent: list[str] = []

    async def send(self, event: Event) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(event.key)

    async def send_alert(self, text: str) -> None:
        raise AssertionError("these tests send no alerts")


def unused_client() -> httpx.AsyncClient:
    """A client that fails if anything tries to use it."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no HTTP call expected")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def example_config(tmp_path: Path) -> RelayConfig:
    """The shipped example config, so it stays valid for R3."""
    return load_config(
        Settings(
            config_path=REPO_ROOT / "relay.example.yaml",
            db_path=tmp_path / "relay.db",
        )
    )


def test_build_routes_makes_a_discord_webhook(tmp_path: Path) -> None:
    """Test 24a: the example config builds one Discord route."""
    config = example_config(tmp_path)

    routes = build_routes(
        config, {"DISCORD_WEBHOOK_FARM": WEBHOOK_URL}, unused_client()
    )

    assert list(routes) == ["discord_farm"]
    route = routes["discord_farm"]
    assert isinstance(route, DiscordWebhook)
    assert route.name == "discord_farm"


def test_build_routes_needs_the_webhook_variable(tmp_path: Path) -> None:
    """Test 24b: a missing or empty variable names the route and the variable."""
    config = example_config(tmp_path)
    client = unused_client()

    for environ in ({}, {"DISCORD_WEBHOOK_FARM": "   "}):
        with pytest.raises(ConfigError) as excinfo:
            build_routes(config, environ, client)

        message = str(excinfo.value)
        assert "discord_farm" in message
        assert "DISCORD_WEBHOOK_FARM" in message
        assert "missing" in message
        assert WEBHOOK_URL not in message


def test_build_routes_rejects_unsupported_types(tmp_path: Path) -> None:
    """Test 24c: a telegram route is not supported in this version."""
    path = tmp_path / "relay.yaml"
    path.write_text(TELEGRAM_YAML, encoding="utf-8")
    config = load_config(Settings(config_path=path, db_path=tmp_path / "relay.db"))

    with pytest.raises(ConfigError) as excinfo:
        build_routes(config, {}, unused_client())

    assert "telegram" in str(excinfo.value)
    assert "not supported" in str(excinfo.value)


def test_routes_for_page_keeps_the_page_order() -> None:
    """Test 25: the Page's order wins, not the routes dictionary's."""
    page = Page(
        id="100000000000001",
        name="Example Farm",
        token_env="PAGE_TOKEN_EXAMPLE_FARM",
        sources=["messenger"],
        routes=["b", "a"],
    )
    route_a = FakeRoute("a")
    route_b = FakeRoute("b")

    selected = routes_for_page(page, {"a": route_a, "b": route_b})

    assert selected == [route_b, route_a]

def test_routes_for_page_rejects_an_undefined_route() -> None:
    """Test 25b: a Page that names a missing route is a config error."""
    page = Page(
        id="100000000000001",
        name="Example Farm",
        token_env="PAGE_TOKEN_EXAMPLE_FARM",
        sources=["messenger"],
        routes=["nowhere"],
    )

    with pytest.raises(ConfigError) as excinfo:
        routes_for_page(page, {"a": FakeRoute("a")})

    message = str(excinfo.value)
    assert "Example Farm" in message
    assert "route 'nowhere'" in message
    assert "not defined" in message




def test_deliver_sends_to_every_route(tmp_path: Path) -> None:
    """Test 26: both routes are sent and marked."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route_a, route_b = FakeRoute("a"), FakeRoute("b")

    result = asyncio.run(deliver(event, [route_a, route_b], store))

    assert result.sent == ("a", "b")
    assert result.skipped == ()
    assert result.failed == ()
    assert route_a.sent == [event.key]
    assert route_b.sent == [event.key]
    assert store.delivered(event.key, "a")
    assert store.delivered(event.key, "b")
    store.close()


def test_deliver_skips_routes_that_already_had_it(tmp_path: Path) -> None:
    """Test 27: delivering the same event again sends nothing."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route_a, route_b = FakeRoute("a"), FakeRoute("b")
    asyncio.run(deliver(event, [route_a, route_b], store))

    result = asyncio.run(deliver(event, [route_a, route_b], store))

    assert result.sent == ()
    assert result.skipped == ("a", "b")
    assert result.failed == ()
    assert route_a.sent == [event.key]
    assert route_b.sent == [event.key]
    store.close()


def test_one_failing_route_does_not_block_another(tmp_path: Path) -> None:
    """Test 28: a failed route is retried later; a sent one never is."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route_a = FakeRoute("a", error=RouteError("route 'a': Discord answered HTTP 500"))
    route_b = FakeRoute("b")

    result = asyncio.run(deliver(event, [route_a, route_b], store))

    assert result.failed == ("a",)
    assert result.sent == ("b",)
    assert result.skipped == ()
    assert not store.delivered(event.key, "a")
    assert store.delivered(event.key, "b")

    route_a.error = None
    result = asyncio.run(deliver(event, [route_a, route_b], store))

    assert result.sent == ("a",)
    assert result.skipped == ("b",)
    assert result.failed == ()
    assert route_b.sent == [event.key]
    store.close()


def test_other_errors_propagate(tmp_path: Path) -> None:
    """Test 29: only RouteError is caught; a bug still surfaces."""
    store = SeenStore(tmp_path / "relay.db")

    with pytest.raises(ValueError, match="bug"):
        asyncio.run(
            deliver(make_event(), [FakeRoute("a", error=ValueError("bug"))], store)
        )

    store.close()


def test_logs_never_carry_customer_text(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Test 30: at DEBUG, no log line has text, names or the webhook token."""
    caplog.set_level(logging.DEBUG)
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route_a = FakeRoute("a", error=RouteError("route 'a': Discord answered HTTP 500"))
    route_b = FakeRoute("b")

    asyncio.run(deliver(event, [route_a, route_b], store))
    route_a.error = None
    asyncio.run(deliver(event, [route_a, route_b], store))

    assert caplog.records
    assert any("route a failed" in record.getMessage() for record in caplog.records)
    for record in caplog.records:
        message = record.getMessage()
        assert "Test Customer" not in message
        assert "Do you have eggs?" not in message
        assert "SECRET-TOKEN" not in message
    store.close()


def test_cli_quiets_the_http_loggers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Test 31: httpx and httpcore log at WARNING, not INFO, after startup."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("RELAY_CONFIG_PATH", str(tmp_path / "missing.yaml"))
    monkeypatch.setenv("RELAY_DB_PATH", str(tmp_path / "relay.db"))
    monkeypatch.delenv("RELAY_LOG_LEVEL", raising=False)
    logging.getLogger("httpx").setLevel(logging.NOTSET)
    logging.getLogger("httpcore").setLevel(logging.NOTSET)

    assert cli.main(["check-config"]) == 2  # the config file does not exist

    assert logging.getLogger("httpx").level == logging.WARNING
    assert logging.getLogger("httpcore").level == logging.WARNING



# R4: a poison message is given up on; a broken route is not.


class AlertRecorder:
    """The alert callable given to ``deliver``, recording the texts."""

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def __call__(self, text: str) -> None:
        self.texts.append(text)


def refused(kind: str) -> RouteError:
    return RouteError("route 'a': Discord answered HTTP 400", kind=kind)


def test_a_message_three_refusals_old_is_given_up(tmp_path: Path) -> None:
    """Test 6: after three "message" refusals it is skipped, alerted once."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route = FakeRoute("a", error=refused("message"))
    alerts = AlertRecorder()

    first = asyncio.run(deliver(event, [route], store, alert=alerts))
    second = asyncio.run(deliver(event, [route], store, alert=alerts))
    third = asyncio.run(deliver(event, [route], store, alert=alerts))

    assert first.failed == ("a",)
    assert first.given_up == ()
    assert second.failed == ("a",)
    assert second.given_up == ()
    assert third.failed == ()
    assert third.given_up == ("a",)
    assert third.errors == ()
    assert store.delivered(event.key, "a")

    assert len(alerts.texts) == 1
    text = alerts.texts[0]
    assert "could not be posted" in text
    assert "Example Farm" in text
    assert "Messenger" in text
    assert event.link in text
    assert "Test Customer" not in text
    assert "Do you have eggs?" not in text
    store.close()


def test_a_temporary_failure_is_never_given_up(tmp_path: Path) -> None:
    """Test 7: a retryable failure may last forever; the message still waits."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route = FakeRoute("a", error=refused("temporary"))
    alerts = AlertRecorder()

    for _ in range(5):
        result = asyncio.run(deliver(event, [route], store, alert=alerts))

        assert result.failed == ("a",)
        assert result.given_up == ()
        assert len(result.errors) == 1

    assert not store.delivered(event.key, "a")
    assert alerts.texts == []
    store.close()


def test_a_success_clears_the_failure_count(tmp_path: Path) -> None:
    """Test 8: two failures, a success, then two more: still not given up."""
    store = SeenStore(tmp_path / "relay.db")
    event = make_event()
    route = FakeRoute("a", error=refused("message"))
    alerts = AlertRecorder()

    for _ in range(2):
        asyncio.run(deliver(event, [route], store, alert=alerts))
    route.error = None
    assert asyncio.run(deliver(event, [route], store, alert=alerts)).sent == ("a",)

    # Forget the mark, so the counter alone decides. Was it not cleared by the
    # success, these two refusals would be the fourth and fifth, and give up.
    route.error = refused("message")
    connection = sqlite3.connect(tmp_path / "relay.db")
    try:
        with connection:
            connection.execute("DELETE FROM deliveries WHERE route = ?", ("a",))
    finally:
        connection.close()

    for _ in range(2):
        result = asyncio.run(deliver(event, [route], store, alert=alerts))

        assert result.failed == ("a",)
        assert result.given_up == ()

    assert alerts.texts == []
    store.close()

