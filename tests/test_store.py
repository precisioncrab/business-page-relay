from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from business_page_relay.store import SeenStore


def test_mark_delivered_is_idempotent(tmp_path: Path) -> None:
    with SeenStore(tmp_path / "relay.db") as store:
        assert store.delivered("messenger:m_1", "discord_farm") is False
        store.mark_delivered("messenger:m_1", "discord_farm", "100000000000001")
        assert store.delivered("messenger:m_1", "discord_farm") is True

        store.mark_delivered("messenger:m_1", "discord_farm", "100000000000001")
        assert store.delivered("messenger:m_1", "discord_farm") is True


def test_delivery_is_tracked_per_route(tmp_path: Path) -> None:
    with SeenStore(tmp_path / "relay.db") as store:
        store.mark_delivered("messenger:m_1", "route_a", "100000000000001")

        assert store.delivered("messenger:m_1", "route_a") is True
        assert store.delivered("messenger:m_1", "route_b") is False


def test_cursor_round_trip(tmp_path: Path) -> None:
    with SeenStore(tmp_path / "relay.db") as store:
        assert store.get_cursor("100000000000001", "messenger") is None

        store.set_cursor("100000000000001", "messenger", "cursor-1")
        assert store.get_cursor("100000000000001", "messenger") == "cursor-1"

        store.set_cursor("100000000000001", "messenger", "cursor-2")
        assert store.get_cursor("100000000000001", "messenger") == "cursor-2"
        assert store.get_cursor("100000000000002", "messenger") is None


def test_data_survives_close_and_reopen(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"

    with SeenStore(path) as store:
        store.mark_delivered("messenger:m_1", "discord_farm", "100000000000001")
        store.set_cursor("100000000000001", "messenger", "cursor-1")

    with SeenStore(path) as store:
        assert store.delivered("messenger:m_1", "discord_farm") is True
        assert store.get_cursor("100000000000001", "messenger") == "cursor-1"


def test_prune_deletes_only_old_rows(tmp_path: Path) -> None:
    path = tmp_path / "relay.db"
    with SeenStore(path) as store:
        store.mark_delivered("messenger:old", "discord_farm", "100000000000001")
        store.mark_delivered("messenger:new", "discord_farm", "100000000000001")
        store.set_cursor("100000000000001", "messenger", "cursor-1")

    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "UPDATE deliveries SET delivered_at = ? WHERE key = ?",
                (old, "messenger:old"),
            )
    finally:
        connection.close()

    with SeenStore(path) as store:
        assert store.prune(90) == 1
        assert store.delivered("messenger:old", "discord_farm") is False
        assert store.delivered("messenger:new", "discord_farm") is True
        assert store.get_cursor("100000000000001", "messenger") == "cursor-1"
