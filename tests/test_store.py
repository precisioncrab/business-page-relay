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


# R4: failure counters and alert state.


def test_record_failure_counts_up_and_clear_resets_it(tmp_path: Path) -> None:
    """Test 2: three failures, then a success starts the count again."""
    with SeenStore(tmp_path / "relay.db") as store:
        assert store.record_failure("messenger:m_1", "discord_farm") == 1
        assert store.record_failure("messenger:m_1", "discord_farm") == 2
        assert store.record_failure("messenger:m_1", "discord_farm") == 3

        store.clear_failure("messenger:m_1", "discord_farm")

        assert store.record_failure("messenger:m_1", "discord_farm") == 1
        assert store.record_failure("messenger:m_1", "discord_other") == 1


def test_open_problem_keeps_the_first_time_and_marks_sent(tmp_path: Path) -> None:
    """Test 3: the grace period runs from the first failure, not the last."""
    with SeenStore(tmp_path / "relay.db") as store:
        since = store.open_problem("token:100000000000001:messenger")

        assert store.problem("token:100000000000001:messenger") == (since, False)
        assert store.open_problem("token:100000000000001:messenger") == since
        assert store.problem("token:100000000000001:messenger") == (since, False)

        store.mark_alert_sent("token:100000000000001:messenger")

        assert store.problem("token:100000000000001:messenger") == (since, True)
        assert store.problem("route:nothing") is None


def test_close_problem_says_whether_an_alert_had_been_sent(tmp_path: Path) -> None:
    """Test 4: only a problem people heard about deserves a "works again"."""
    with SeenStore(tmp_path / "relay.db") as store:
        assert store.close_problem("unknown") is False

        store.open_problem("meta:100000000000001:messenger")
        assert store.close_problem("meta:100000000000001:messenger") is False

        store.open_problem("route:discord_farm")
        store.mark_alert_sent("route:discord_farm")
        assert store.close_problem("route:discord_farm") is True
        assert store.problem("route:discord_farm") is None


def test_problems_and_failures_survive_a_reopen_and_old_ones_are_pruned(
    tmp_path: Path,
) -> None:
    """Test 5: state is in the file, and prune drops a 100-day-old failure."""
    path = tmp_path / "relay.db"
    with SeenStore(path) as store:
        store.open_problem("token:100000000000001:messenger")
        store.mark_alert_sent("token:100000000000001:messenger")
        store.record_failure("messenger:old", "discord_farm")
        store.record_failure("messenger:new", "discord_farm")

    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    connection = sqlite3.connect(path)
    try:
        with connection:
            connection.execute(
                "UPDATE failures SET first_failed_at = ? WHERE key = ?",
                (old, "messenger:old"),
            )
    finally:
        connection.close()

    with SeenStore(path) as store:
        since, sent = store.problem("token:100000000000001:messenger")
        assert sent is True
        assert since < datetime.now(timezone.utc)
        assert store.record_failure("messenger:new", "discord_farm") == 2

        assert store.prune(90) == 1

        # The old counter is gone, so it starts at one again; the new one stays.
        assert store.record_failure("messenger:old", "discord_farm") == 1
        assert store.record_failure("messenger:new", "discord_farm") == 3

