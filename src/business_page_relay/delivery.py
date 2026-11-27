"""Build the configured routes and deliver events to them.

A delivery is recorded per route, so a route that already got an event never
gets it again, and one broken route never blocks the others.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import httpx

from business_page_relay.config import ConfigError, DiscordRoute, Page, RelayConfig
from business_page_relay.events import Event
from business_page_relay.routes import Route, RouteError
from business_page_relay.routes.discord import DiscordWebhook
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)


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
    failed: tuple[str, ...]  # raised RouteError


async def deliver(
    event: Event, routes: Sequence[Route], store: SeenStore
) -> DeliveryResult:
    """Send one Event to each route that has not had it yet.

    A successful route is marked at once, so later failures elsewhere never
    cause it to resend.
    """
    sent: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []

    for route in routes:
        if store.delivered(event.key, route.name):
            skipped.append(route.name)
            continue
        try:
            await route.send(event)
        except RouteError as exc:
            failed.append(route.name)
            logger.warning(
                "route %s failed for %s: %s", route.name, event.key, exc
            )
        else:
            store.mark_delivered(event.key, route.name, event.page_id)
            sent.append(route.name)

    return DeliveryResult(tuple(sent), tuple(skipped), tuple(failed))
