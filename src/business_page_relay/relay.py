"""One poll pass: every Page, every source, deliver, then save the cursors.

A cursor is saved only after every event it covers was delivered to every
route, so a failed route is retried on the next pass while the routes that
already had the event are skipped.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass

import httpx

from business_page_relay.config import ConfigError, Page, RelayConfig
from business_page_relay.delivery import Alert, build_routes, deliver, routes_for_page
from business_page_relay.graph import GraphClient, GraphError
from business_page_relay.routes import Route, RouteError
from business_page_relay.sources import Source
from business_page_relay.sources.messenger import MessengerSource
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)

# The sources this build can poll. Any other name in the config is a warning.
SOURCE_KINDS = ("messenger",)


@dataclass(frozen=True)
class PollSummary:
    """Counts for one poll pass, the only thing the CLI prints."""

    pages: int
    new: int  # events the sources returned
    sent: int  # route deliveries made
    skipped: int  # route deliveries already done before
    failed: int  # route deliveries that raised RouteError
    errors: int  # source polls that raised GraphError or ConfigError
    given_up: int = 0  # route deliveries dropped by the give-up rule


@dataclass(frozen=True)
class SourceOutcome:
    """What one source of one Page did in one pass of the loop."""

    page_id: str
    source: str
    new: int
    sent: int
    skipped: int
    failed: int
    given_up: int
    error: Exception | None  # the GraphError or ConfigError, if the poll raised
    route_errors: tuple[RouteError, ...]  # one per failed delivery, in order
    routes_ok: tuple[str, ...] = ()  # routes that sent and never failed, once each


def source_for(
    name: str,
    graph: GraphClient,
    environ: Mapping[str, str],
    backfill: int,
) -> Source | None:
    """A poller for one source name, or None when this build has none."""
    if name == "messenger":
        return MessengerSource(graph, environ, backfill=backfill)
    return None


async def poll_source(
    page: Page,
    source: Source,
    page_routes: list[Route],
    store: SeenStore,
    alert: Alert | None = None,
) -> SourceOutcome:
    """Poll one source of one Page and deliver what it found.

    The cursor is saved only when every delivery that was tried succeeded. A
    message the give-up rule dropped does not count as a failure, so a payload
    Discord will never accept cannot hold the cursor back forever. An exception
    from the poll is returned, not raised, so one broken Page never stops the
    others.
    """
    try:
        result = await source.poll(page, store)
    except (GraphError, ConfigError) as exc:
        logger.warning(
            "page %s: source %s failed: %s (code %s)",
            page.id,
            source.name,
            exc.__class__.__name__,
            getattr(exc, "code", None),
        )
        return SourceOutcome(page.id, source.name, 0, 0, 0, 0, 0, exc, ())

    sent = 0
    skipped = 0
    failed = 0
    given_up = 0
    route_errors: list[RouteError] = []
    routes_ok: list[str] = []
    for event in result.events:
        outcome = await deliver(event, page_routes, store, alert=alert)
        sent += len(outcome.sent)
        skipped += len(outcome.skipped)
        failed += len(outcome.failed)
        given_up += len(outcome.given_up)
        route_errors.extend(outcome.errors)
        routes_ok.extend(outcome.sent)

    if result.cursor is not None and failed == 0:
        store.set_cursor(page.id, source.name, result.cursor)

    logger.info(
        "page %s: source %s: %d new, %d sent, %d skipped, %d failed, %d given up",
        page.id,
        source.name,
        len(result.events),
        sent,
        skipped,
        failed,
        given_up,
    )
    return SourceOutcome(
        page.id,
        source.name,
        len(result.events),
        sent,
        skipped,
        failed,
        given_up,
        None,
        tuple(route_errors),
        _routes_that_worked(routes_ok, route_errors),
    )


def _routes_that_worked(
    sent: list[str], errors: list[RouteError]
) -> tuple[str, ...]:
    """Routes that took a message this pass and refused none, once each.

    A skip is no evidence: it means the route took that message on an earlier
    pass, and a route that is broken now still skips old messages.
    """
    failed = {error.route for error in errors}
    return tuple(name for name in dict.fromkeys(sent) if name not in failed)


async def poll_once(
    config: RelayConfig,
    environ: Mapping[str, str],
    store: SeenStore,
    client: httpx.AsyncClient,
    backfill: int = 0,
) -> PollSummary:
    """Poll every source once, deliver everything new, save the cursors."""
    routes = build_routes(config, environ, client)
    graph = GraphClient(config.graph_api_version, client)

    pages = 0
    new = 0
    sent = 0
    skipped = 0
    failed = 0
    errors = 0
    given_up = 0

    for page in config.pages:
        pages += 1
        for name in page.sources:
            source = source_for(name, graph, environ, backfill)
            if source is None:
                logger.warning(
                    "page %s: source %s not implemented yet, skipped", page.id, name
                )
                continue

            outcome = await poll_source(
                page, source, routes_for_page(page, routes), store
            )
            new += outcome.new
            sent += outcome.sent
            skipped += outcome.skipped
            failed += outcome.failed
            given_up += outcome.given_up
            if outcome.error is not None:
                errors += 1

    return PollSummary(
        pages=pages,
        new=new,
        sent=sent,
        skipped=skipped,
        failed=failed,
        errors=errors,
        given_up=given_up,
    )


__all__ = [
    "SOURCE_KINDS",
    "PollSummary",
    "SourceOutcome",
    "poll_once",
    "poll_source",
    "source_for",
]
