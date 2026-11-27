"""Sources turn Page activity into Events. Protocols only for now."""

from __future__ import annotations

from typing import Protocol

from business_page_relay.config import Page
from business_page_relay.events import Event
from business_page_relay.store import SeenStore


class Source(Protocol):
    """One poller, for example Messenger conversations of one Page."""

    name: str  # messenger, comments, instagram_dm, instagram_comments

    async def poll(self, page: Page, store: SeenStore) -> list[Event]:
        """Return the new Events for this Page; update the store as needed."""
        ...


__all__ = ["Source"]
