"""Health alerts: one message per outage, plus a note when it is over.

The state lives in the SQLite store, so a restart never repeats an alert that
already went out. A problem that just started waits for a grace period before
it is announced, so a single slow request does not wake anyone; a broken token
or a broken route is announced at once.

Texts name Pages, sources and routes only. They never carry customer names,
message text or a secret: they are built by the runner and printed by the route.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta

from business_page_relay.routes import Route, RouteError
from business_page_relay.store import SeenStore

logger = logging.getLogger(__name__)

GRACE_SECONDS = 900


class Health:
    """Announces problems and their ends to the alert routes."""

    def __init__(
        self,
        store: SeenStore,
        alert_routes: Sequence[Route],
        clock: Callable[[], datetime],
        grace_seconds: int = GRACE_SECONDS,
    ) -> None:
        self._store = store
        self._routes = list(alert_routes)
        self._clock = clock
        self._grace = grace_seconds

    async def problem(self, name: str, text: str, immediate: bool) -> None:
        """Note a problem and announce it once, at once or after the grace.

        A route that cannot take the alert is logged and ignored, so a broken
        alert route never raises into the poll loop; the alert is tried again
        on the next call.
        """
        self._store.open_problem(name, self._clock())
        state = self._store.problem(name)
        if state is None:
            return
        since, sent = state
        if sent:
            return
        if not immediate and self._clock() - since < timedelta(seconds=self._grace):
            return
        if await self._send(text):
            self._store.mark_alert_sent(name)

    async def ok(self, name: str, text: str) -> None:
        """Close a problem; send the "works again" note if one was announced."""
        if not self._store.close_problem(name):
            return
        await self._send(text)

    async def announce(self, text: str) -> None:
        """Send one message to every alert route, outside the problem bookkeeping.

        The runner uses this for a message the give-up rule dropped: it happens
        once, so it is not an outage and gets no "works again" note.
        """
        await self._send(text)

    async def _send(self, text: str) -> bool:
        """Send ``text`` to every alert route; True when at least one took it."""
        delivered = False
        for route in self._routes:
            try:
                await route.send_alert(text)
            except RouteError as exc:
                logger.warning("alert route %s failed: %s", route.name, exc)
            else:
                delivered = True
        return delivered


__all__ = ["GRACE_SECONDS", "Health"]
