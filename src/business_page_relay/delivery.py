"""Build the configured routes and deliver events to them.

A delivery is recorded per route, so a route that already got an event never
gets it again, and one broken route never blocks the others.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass

import httpx

from business_page_relay.config import ConfigError, DiscordRoute, Page, RelayConfig
from business_page_relay.events import Event
from business_page_relay.routes import Route, RouteError
from business_page_relay.routes.discord import SOURCE_LABELS, DiscordWebhook
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)

# How many times a route may refuse one message before it is skipped for good.
GIVE_UP_AFTER = 3

Alert = Callable[[str], Awaitable[None]]


def build_routes(
    config: RelayConfig, environ: Mapping[str, str], client: httpx.AsyncClient
) -> dict[str, Route]:
    """Turn the route entries in the config into working Route objects.

    Secrets come from ``environ`` (the environment merged with ``.env``), so a
    missing one fails here with the route and variable named, and never a value.
    """
    routes: dict[str, Route] = {}
    for name, route in config.routes.items():
        if isinstance(route, DiscordRoute):
            webhook_url = (environ.get(route.webhook_env) or "").strip()
            if not webhook_url:
                raise ConfigError(
                    f"route {name!r}: env var {route.webhook_env} is missing"
                )
            routes[name] = DiscordWebhook(name, webhook_url, client)
        else:
            raise ConfigError(
                f"route {name!r}: type {route.type} is not supported in this version"
            )
    return routes


def routes_for_page(page: Page, routes: Mapping[str, Route]) -> list[Route]:
    """The Page's routes, in the order the Page lists them."""
    selected: list[Route] = []
    for name in page.routes:
        route = routes.get(name)
        if route is None:
            raise ConfigError(
                f"page {page.name!r}: route {name!r} is not defined in routes"
            )
        selected.append(route)
    return selected


@dataclass(frozen=True)
class DeliveryResult:
    """What one delivery pass did with one Event."""

    sent: tuple[str, ...]  # route names sent this time
    skipped: tuple[str, ...]  # already delivered before
    failed: tuple[str, ...]  # raised RouteError, retried next pass
    given_up: tuple[str, ...] = ()  # refused for good and marked as seen
    errors: tuple[RouteError, ...] = ()  # one per failed name, in order


def _source_label(source: str) -> str:
    """The words the route uses for a source, for alert texts."""
    return SOURCE_LABELS.get(source, source)


def _give_up_text(event: Event, route_name: str) -> str:
    """The alert for a message Discord refused for good.

    It names the Page and the route only: never the customer, never the text.
    """
    return (
        f"A {_source_label(event.source)} message to page '{event.page_name}'"
        f" could not be posted to route '{route_name}' and was skipped"
        f" (Discord refused it {GIVE_UP_AFTER} times)."
        f" Read it in the inbox: {event.link}"
    )


async def deliver(
    event: Event,
    routes: Sequence[Route],
    store: SeenStore,
    alert: Alert | None = None,
) -> DeliveryResult:
    """Send one Event to each route that has not had it yet.

    A successful route is marked at once, so later failures elsewhere never
    cause it to resend. A route that keeps refusing a message for a reason the
    message cannot fix is given up on, so one poison message never blocks the
    cursor forever.
    """
    sent: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    given_up: list[str] = []
    errors: list[RouteError] = []

    for route in routes:
        if store.delivered(event.key, route.name):
            skipped.append(route.name)
            continue
        try:
            await route.send(event)
        except RouteError as exc:
            exc.route = route.name
            count = store.record_failure(event.key, route.name)
            if exc.kind == "message" and count >= GIVE_UP_AFTER:
                await _give_up(event, route.name, count, alert, store, given_up)
            else:
                failed.append(route.name)
                errors.append(exc)
                logger.warning(
                    "route %s failed for %s: %s", route.name, event.key, exc
                )
        else:
            store.mark_delivered(event.key, route.name, event.page_id)
            store.clear_failure(event.key, route.name)
            sent.append(route.name)

    return DeliveryResult(
        tuple(sent), tuple(skipped), tuple(failed), tuple(given_up), tuple(errors)
    )


async def _give_up(
    event: Event,
    route_name: str,
    count: int,
    alert: Alert | None,
    store: SeenStore,
    given_up: list[str],
) -> None:
    """Stop trying one message on one route: mark it seen and say so once."""
    store.mark_delivered(event.key, route_name, event.page_id)
    given_up.append(route_name)
    logger.warning(
        "route %s: gave up on %s after %d refusals", route_name, event.key, count
    )
    if alert is not None:
        await alert(_give_up_text(event, route_name))
