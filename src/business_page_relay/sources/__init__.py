"""Sources turn Page activity into Events, plus a cursor to save after delivery.

A source reads its cursor from the store but never writes it: the caller saves
the cursor only once every event it returned was delivered.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from business_page_relay.config import Page
from business_page_relay.events import Event
from business_page_relay.store import SeenStore


@dataclass(frozen=True)
class PollResult:
    """What one poll found, and how far it read."""

    events: tuple[Event, ...]  # oldest first
    cursor: str | None  # save once every event was delivered; None = leave as is


class Source(Protocol):
    """One poller, for example Messenger conversations of one Page."""

    name: str  # messenger, comments, instagram_dm, instagram_comments

    async def poll(self, page: Page, store: SeenStore) -> PollResult:
        """Return the new Events for this Page; never write the cursor."""
        ...


__all__ = ["PollResult", "Source"]
