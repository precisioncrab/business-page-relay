"""SQLite store for "already delivered" keys and poll cursors.

It holds IDs, route names and timestamps only, never message text or names.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import TracebackType

_SCHEMA = """
CREATE TABLE IF NOT EXISTS deliveries (
    key TEXT NOT NULL,
    route TEXT NOT NULL,
    page_id TEXT NOT NULL,
    delivered_at TEXT NOT NULL,
    PRIMARY KEY (key, route)
);
CREATE TABLE IF NOT EXISTS cursors (
    page_id TEXT NOT NULL,
    source TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (page_id, source)
);
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class SeenStore:
    """What has been sent, and how far each source has been read."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn: sqlite3.Connection | None = sqlite3.connect(str(self.path))
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)
        self._conn.commit()

    @property
    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("store is closed")
        return self._conn

    def delivered(self, key: str, route: str) -> bool:
        row = self._db.execute(
            "SELECT 1 FROM deliveries WHERE key = ? AND route = ?", (key, route)
        ).fetchone()
        return row is not None

    def mark_delivered(self, key: str, route: str, page_id: str) -> None:
        """Remember a delivery. Marking the same key and route twice is a no-op."""
        with self._db:
            self._db.execute(
                "INSERT OR IGNORE INTO deliveries (key, route, page_id, delivered_at)"
                " VALUES (?, ?, ?, ?)",
                (key, route, page_id, _utc_now_iso()),
            )

    def get_cursor(self, page_id: str, source: str) -> str | None:
        row = self._db.execute(
            "SELECT value FROM cursors WHERE page_id = ? AND source = ?",
            (page_id, source),
        ).fetchone()
        return row[0] if row is not None else None

    def set_cursor(self, page_id: str, source: str, value: str) -> None:
        with self._db:
            self._db.execute(
                "INSERT INTO cursors (page_id, source, value) VALUES (?, ?, ?)"
                " ON CONFLICT(page_id, source) DO UPDATE SET value = excluded.value",
                (page_id, source, value),
            )

    def prune(self, older_than_days: int = 90) -> int:
        """Delete delivery rows older than that many days; return how many went.

        Timestamps are always written as UTC ISO 8601 by this store, so string
        order is time order and SQL can do the comparison.
        """
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=older_than_days)
        ).isoformat()
        with self._db:
            cursor = self._db.execute(
                "DELETE FROM deliveries WHERE delivered_at < ?", (cutoff,)
            )
        return cursor.rowcount

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> SeenStore:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()
