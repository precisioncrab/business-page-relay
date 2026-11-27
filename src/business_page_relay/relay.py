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

from business_page_relay.config import ConfigError, RelayConfig
from business_page_relay.delivery import build_routes, deliver, routes_for_page
from business_page_relay.graph import GraphClient, GraphError
from business_page_relay.sources import Source
from business_page_relay.sources.messenger import MessengerSource
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PollSummary:
    """Counts for one poll pass, the only thing the CLI prints."""

    pages: int
    new: int  # events the sources returned
    sent: int  # route deliveries made
    skipped: int  # route deliveries already done before
    failed: int  # route deliveries that raised RouteError
    errors: int  # source polls that raised GraphError or ConfigError


def _source_for(
    name: str,
    graph: GraphClient,
    environ: Mapping[str, str],
    backfill: int,
) -> Source | None:
    if name == "messenger":
        return MessengerSource(graph, environ, backfill=backfill)
    return None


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

    for page in config.pages:
        pages += 1
        for name in page.sources:
            source = _source_for(name, graph, environ, backfill)
            if source is None:
                logger.warning(
                    "page %s: source %s not implemented yet, skipped", page.id, name
                )
                continue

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
                errors += 1
                continue

            page_routes = routes_for_page(page, routes)
            new += len(result.events)
            source_sent = 0
            source_skipped = 0
            source_failed = 0
            for event in result.events:
                outcome = await deliver(event, page_routes, store)
                source_sent += len(outcome.sent)
                source_skipped += len(outcome.skipped)
                source_failed += len(outcome.failed)
            sent += source_sent
            skipped += source_skipped
            failed += source_failed

            if result.cursor is not None and source_failed == 0:
                store.set_cursor(page.id, source.name, result.cursor)

            logger.info(
                "page %s: source %s: %d new, %d sent, %d skipped, %d failed",
                page.id,
                source.name,
                len(result.events),
                source_sent,
                source_skipped,
                source_failed,
            )


    return PollSummary(
        pages=pages,
        new=new,
        sent=sent,
        skipped=skipped,
        failed=failed,
        errors=errors,
    )


__all__ = ["PollSummary", "poll_once"]
