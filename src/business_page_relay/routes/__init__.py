"""Routes deliver Events to a chat app."""

from __future__ import annotations

from typing import Protocol

from business_page_relay.events import Event


class RouteError(Exception):
    """A send failed.

    The message names the route and the HTTP status or error kind, never the
    destination secret (a webhook URL contains its token).

    ``kind`` says what the caller can do about it:

    - ``message``: this message can never be posted, so retrying it is useless;
    - ``route``: the route itself is broken (deleted webhook, wrong token),
      which needs a person;
    - ``temporary``: worth retrying later (rate limit, 5xx, connection error).

    ``route`` holds the route name once :func:`delivery.deliver` saw the error,
    so health alerts can name the route without parsing the message.
    """

    route: str | None = None  # filled in by delivery.deliver

    def __init__(self, message: str, kind: str = "temporary") -> None:
        super().__init__(message)
        self.kind = kind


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
