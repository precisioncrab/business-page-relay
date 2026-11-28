"""The long-running loop: poll each source when it is due, back off, stay alive.

One source failing never stops the others: a poll error is recorded, health is
told, and that source is simply scheduled again later. Routes are built once,
the heartbeat file is refreshed after every cycle, and old rows are pruned once
a day so the SQLite file does not grow forever.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from business_page_relay.config import ConfigError, Page, RelayConfig
from business_page_relay.delivery import build_routes, routes_for_page
from business_page_relay.graph import (
    GraphAuthError,
    GraphClient,
    GraphPermissionError,
)
from business_page_relay.health import Health
from business_page_relay.relay import SourceOutcome, poll_source, source_for
from business_page_relay.routes import Route
from business_page_relay.sources import Source
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)

HEARTBEAT_NAME = "heartbeat"
PRUNE_DAYS = 90
PRUNE_EVERY = timedelta(hours=24)
TOKEN_RETRY_SECONDS = 900
MAX_BACKOFF_SECONDS = 900
MIN_SLEEP_SECONDS = 1.0
UTC = timezone.utc

Sleeper = Callable[[float], Awaitable[None]]


@dataclass
class _Job:
    """One source of one Page, and when it should be polled next."""

    page: Page
    source: Source
    next_poll_at: datetime
    failures: int = 0


@dataclass
class _Counts:
    """What one cycle did, for the one INFO line it logs."""

    polls: int = 0
    new: int = 0
    sent: int = 0
    skipped: int = 0
    failed: int = 0
    given_up: int = 0
    errors: int = 0


def _alert_routes(config: RelayConfig, routes: Mapping[str, Route]) -> list[Route]:
    """The routes the config names for alerts, in its order."""
    selected: list[Route] = []
    for name in config.alerts.routes:
        route = routes.get(name)
        if route is None:
            raise ConfigError(f"alerts: route {name!r} is not defined in routes")
        selected.append(route)
    return selected


def _build_jobs(
    config: RelayConfig,
    graph: GraphClient,
    environ: Mapping[str, str],
    now: datetime,
) -> list[_Job]:
    """One job per source this build can poll; warn once for the others."""
    jobs: list[_Job] = []
    for page in config.pages:
        for name in page.sources:
            source = source_for(name, graph, environ, 0)
            if source is None:
                logger.warning(
                    "page %s: source %s not implemented yet, skipped", page.id, name
                )
                continue
            jobs.append(_Job(page=page, source=source, next_poll_at=now))
    return jobs


def _schedule(job: _Job, interval: int, error: Exception | None, now: datetime) -> None:
    """Pick a source's next poll time from how its last poll went."""
    if error is None:
        job.failures = 0
        job.next_poll_at = now + timedelta(seconds=interval)
        return
    if isinstance(error, (GraphAuthError, GraphPermissionError, ConfigError)):
        # A new token fixes it; there is nothing to gain from hammering Meta.
        job.next_poll_at = now + timedelta(seconds=TOKEN_RETRY_SECONDS)
        return
    job.failures += 1
    wait = min(interval * 2**job.failures, MAX_BACKOFF_SECONDS)
    job.next_poll_at = now + timedelta(seconds=wait)


async def _note_problem(job: _Job, health: Health, error: Exception) -> None:
    """Tell health about a poll that failed, as a token or a Meta problem."""
    page, source = job.page, job.source
    if isinstance(error, (GraphAuthError, GraphPermissionError, ConfigError)):
        await health.problem(
            f"token:{page.id}:{source.name}",
            f"Token for page '{page.name}' stopped working ({source.name}):"
            f" {error.__class__.__name__}."
            ' Renew it: README, "Renewing a token".',
            immediate=True,
        )
        return
    await health.problem(
        f"meta:{page.id}:{source.name}",
        f"Meta has failed for page '{page.name}' ({source.name})"
        f" for over 15 minutes: {error.__class__.__name__}.",
        immediate=False,
    )


async def _note_ok(job: _Job, health: Health) -> None:
    """Close a source's token and Meta problems after a good poll."""
    page, source = job.page, job.source
    await health.ok(
        f"token:{page.id}:{source.name}",
        f"Token for page '{page.name}' works again ({source.name}).",
    )
    await health.ok(
        f"meta:{page.id}:{source.name}",
        f"Meta works again for page '{page.name}' ({source.name}).",
    )


async def _note_route_health(health: Health, outcome: SourceOutcome) -> None:
    """Announce broken or failing routes, and close the ones that worked."""
    for error in outcome.route_errors:
        name = error.route
        if name is None or error.kind == "message":
            # A message Discord will never take says nothing about the route.
            continue
        if error.kind == "route":
            await health.problem(
                f"route:{name}",
                f"Route '{name}' is broken: {error}. Check its webhook.",
                immediate=True,
            )
        else:
            await health.problem(
                f"route:{name}",
                f"Route '{name}' has failed for over 15 minutes: {error}.",
                immediate=False,
            )
    for name in dict.fromkeys(outcome.routes_ok):
        await health.ok(f"route:{name}", f"Route '{name}' works again.")


async def _poll_job(
    job: _Job,
    page_routes: list[Route],
    store: SeenStore,
    health: Health,
    counts: _Counts,
    interval: int,
    now: datetime,
) -> None:
    """Poll one source, deliver, tell health, and schedule it again."""
    counts.polls += 1
    try:
        outcome = await poll_source(
            job.page, job.source, page_routes, store, alert=health.announce
        )
    except Exception as exc:
        # Not a GraphError or a ConfigError, so a bug: log the class only, keep
        # the loop alive, and treat it as Meta being unwell for this source.
        logger.error(
            "page %s: source %s crashed: %s",
            job.page.id,
            job.source.name,
            exc.__class__.__name__,
        )
        counts.errors += 1
        await _note_problem(job, health, exc)
        _schedule(job, interval, exc, now)
        return

    counts.new += outcome.new
    counts.sent += outcome.sent
    counts.skipped += outcome.skipped
    counts.failed += outcome.failed
    counts.given_up += outcome.given_up

    if outcome.error is not None:
        counts.errors += 1
        await _note_problem(job, health, outcome.error)
        _schedule(job, interval, outcome.error, now)
    else:
        await _note_ok(job, health)
        _schedule(job, interval, None, now)

    await _note_route_health(health, outcome)


async def _one_cycle(
    jobs: list[_Job],
    routes: Mapping[str, Route],
    store: SeenStore,
    health: Health,
    interval: int,
    now: datetime,
) -> _Counts:
    """Poll every source that is due; a failing one never stops the rest."""
    counts = _Counts()
    for job in jobs:
        if job.next_poll_at > now:
            continue
        await _poll_job(
            job,
            routes_for_page(job.page, routes),
            store,
            health,
            counts,
            interval,
            now,
        )
    return counts


def _next_delay(jobs: list[_Job], interval: int, now: datetime) -> float:
    """Seconds until the earliest next poll, but never more than one interval.

    The loop wakes at least once per poll interval even when every source is
    waiting out a token or Meta backoff (up to 900 s), so the heartbeat file
    stays younger than the ``health`` limit of 3 intervals plus 60 s.
    """
    if not jobs:
        return float(interval)
    delay = min((job.next_poll_at - now).total_seconds() for job in jobs)
    return max(MIN_SLEEP_SECONDS, min(delay, float(interval)))


async def _wait(
    seconds: float,
    stop: asyncio.Event | None,
    sleep: Callable[..., Awaitable[None]],
) -> None:
    """Sleep, waking at once when ``stop`` is set on a real run.

    Tests inject their own sleep (which advances a fake clock), so that one is
    always called directly.
    """
    if stop is None or sleep is not asyncio.sleep:
        await sleep(seconds)
        return
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


def _write_heartbeat(path: Path, stamp: datetime) -> None:
    """Put the current time in the heartbeat file the ``health`` command reads."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(stamp.isoformat(), encoding="utf-8")
    except OSError as exc:
        reason = exc.strerror or exc.__class__.__name__
        logger.warning("cannot write the heartbeat file: %s", reason)


async def run_forever(
    config: RelayConfig,
    environ: Mapping[str, str],
    store: SeenStore,
    client: httpx.AsyncClient,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    sleep: Callable[..., Awaitable[None]] = asyncio.sleep,
    stop: asyncio.Event | None = None,
    max_cycles: int | None = None,
    heartbeat_path: Path | None = None,
) -> None:
    """Poll forever, or for ``max_cycles`` cycles, or until ``stop`` is set.

    Every cycle polls the sources that are due, updates health, refreshes the
    heartbeat, prunes once a day, logs one line, then sleeps until the earliest
    next poll.
    """
    routes = build_routes(config, environ, client)
    health = Health(store, _alert_routes(config, routes), clock)
    graph = GraphClient(config.graph_api_version, client)
    interval = config.poll_interval_seconds
    jobs = _build_jobs(config, graph, environ, clock())

    cycles = 0
    last_prune: datetime | None = None
    while True:
        if stop is not None and stop.is_set():
            return
        now = clock()
        counts = await _one_cycle(jobs, routes, store, health, interval, now)

        if last_prune is None or now - last_prune >= PRUNE_EVERY:
            removed = store.prune(PRUNE_DAYS)
            last_prune = now
            logger.info("pruned %d rows older than %d days", removed, PRUNE_DAYS)

        if heartbeat_path is not None:
            _write_heartbeat(heartbeat_path, clock())

        cycles += 1
        log = logger.info if counts.polls else logger.debug
        log(
            "cycle %d: %d polls, %d new, %d sent, %d skipped, %d failed,"
            " %d given up, %d errors",
            cycles,
            counts.polls,
            counts.new,
            counts.sent,
            counts.skipped,
            counts.failed,
            counts.given_up,
            counts.errors,
        )

        if max_cycles is not None and cycles >= max_cycles:
            return
        await _wait(_next_delay(jobs, interval, clock()), stop, sleep)


__all__ = ["HEARTBEAT_NAME", "run_forever"]
