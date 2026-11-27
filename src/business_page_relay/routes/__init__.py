"""Routes deliver Events to a chat app. Protocols only for now."""

from __future__ import annotations

from typing import Protocol

from business_page_relay.events import Event


class Route(Protocol):
    """One destination, for example a Discord webhook."""

    name: str

    async def send(self, event: Event) -> None:
        """Deliver one Event. Raise on failure so the caller can retry later."""
        ...

    async def send_alert(self, text: str) -> None:
        """Deliver a health alert. Raise on failure."""
        ...


__all__ = ["Route"]
