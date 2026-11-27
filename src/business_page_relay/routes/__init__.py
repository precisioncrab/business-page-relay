"""Routes deliver Events to a chat app."""

from __future__ import annotations

from typing import Protocol

from business_page_relay.events import Event


class RouteError(Exception):
    """A send failed.

    The message names the route and the HTTP status or error kind, never the
    destination secret (a webhook URL contains its token).
    """


class Route(Protocol):
    """One destination, for example a Discord webhook."""

    name: str

    async def send(self, event: Event) -> None:
        """Deliver one Event. Raise on failure so the caller can retry later."""
        ...

    async def send_alert(self, text: str) -> None:
        """Deliver a health alert. Raise on failure."""
        ...


__all__ = ["Route", "RouteError"]
