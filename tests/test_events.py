"""Tests for the event model."""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

import pytest

from business_page_relay.events import Attachment, Event, inbox_link


def make_event(**overrides: object) -> Event:
    values: dict[str, object] = {
        "source": "messenger",
        "page_id": "100000000000001",
        "page_name": "Example Farm",
        "event_id": "m_abc",
        "thread_id": "t_100000000000003",
        "sender_id": "200000000000002",
        "sender_name": "Test Customer",
        "text": "Do you have eggs this Saturday?",
        "attachments": (),
        "created_time": datetime(2026, 11, 27, 9, 30, tzinfo=timezone.utc),
        "link": inbox_link("100000000000001"),
    }
    values.update(overrides)
    return Event(**values)  # type: ignore[arg-type]


def test_naive_created_time_raises() -> None:
    with pytest.raises(ValueError):
        make_event(created_time=datetime(2026, 11, 27, 9, 30))


def test_key_is_source_and_event_id() -> None:
    event = make_event(source="messenger", event_id="m_abc")
    assert event.key == "messenger:m_abc"


def test_inbox_link() -> None:
    assert (
        inbox_link("42")
        == "https://business.facebook.com/latest/inbox/all?asset_id=42"
    )


def test_event_keeps_attachments_as_a_tuple() -> None:
    photo = Attachment(kind="image", url="https://example.invalid/photo.jpg")
    event = make_event(attachments=[photo])
    assert event.attachments == (photo,)


def test_event_is_frozen_and_aware_times_are_kept() -> None:
    created = datetime(2026, 11, 27, 9, 30, tzinfo=timezone(timedelta(hours=2)))
    event = make_event(created_time=created)

    assert event.created_time == created
    with pytest.raises(FrozenInstanceError):
        event.text = "changed"  # type: ignore[misc]
