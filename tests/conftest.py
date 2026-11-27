"""Shared test values and helpers.

Everything here is scrubbed example data: no real Page, person or token.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from business_page_relay.events import Event

WEBHOOK_URL = "https://discord.example/api/webhooks/1/SECRET-TOKEN"

EVENT_DEFAULTS: dict[str, Any] = {
    "source": "messenger",
    "page_id": "100000000000001",
    "page_name": "Example Farm",
    "event_id": "m_100000000000002",
    "thread_id": "t_100000000000003",
    "sender_id": "100000000000004",
    "sender_name": "Test Customer",
    "text": "Do you have eggs?",
    "attachments": (),
    "created_time": datetime(2026, 11, 27, 9, 0, tzinfo=timezone.utc),
    "link": "https://business.facebook.com/latest/inbox/all?asset_id=100000000000001",
}


def make_event(**overrides: Any) -> Event:
    """An Event with Example Farm / Test Customer defaults plus overrides."""
    values = dict(EVENT_DEFAULTS)
    values.update(overrides)
    return Event(**values)
