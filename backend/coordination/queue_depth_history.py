"""SQLite history of merge-queue depth samples (#5219).

A row exists only for a depth that was actually observed. A failed or missed
sample stores nothing, so readers see the gap between timestamps; nothing here
interpolates, back-fills or substitutes zero.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from coordination.queue_batching import ensure_repo_slug

RETENTION = timedelta(days=30)
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS merge_queue_depth ("
    " repo TEXT NOT NULL, sampled_at REAL NOT NULL, depth INTEGER NOT NULL, capped INTEGER NOT NULL,"
    " PRIMARY KEY (repo, sampled_at)) WITHOUT ROWID"
)


@dataclass(frozen=True, slots=True)
class QueueDepthSample:
    """One observed depth; ``capped`` means the scan hit its limit, so ``depth`` is a lower bound."""

    sampled_at: datetime
    depth: int
    capped: bool


def default_queue_depth_db_path() -> Path:
    override = os.environ.get("DASHBOARD_QUEUE_DEPTH_DB_PATH", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(os.environ.get("DASHBOARD_STATE_DIR", "state")) / "queue_depth.sqlite3"


def _epoch(moment: datetime) -> float:
    if moment.tzinfo is None:
        raise ValueError("sample times must be timezone-aware")
    return moment.timestamp()


class QueueDepthHistory:
    """Durable per-repo depth samples; opens a connection per call, so it is safe across threads."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or default_queue_depth_db_path()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(_SCHEMA)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(str(self._path), timeout=30.0)
        try:
            with db:
                yield db
        finally:
            db.close()

    def record(self, repo: str, depth: int, *, sampled_at: datetime, capped: bool = False) -> None:
        """Store one observed depth and drop the repo's samples older than ``RETENTION``."""
        ensure_repo_slug(repo)
        if isinstance(depth, bool) or not isinstance(depth, int) or depth < 0:
            raise ValueError(f"depth must be a non-negative integer, got {depth!r}")
        at = _epoch(sampled_at)
        with self._connect() as db:
            db.execute("INSERT OR REPLACE INTO merge_queue_depth VALUES (?, ?, ?, ?)", (repo, at, depth, int(capped)))
            db.execute(
                "DELETE FROM merge_queue_depth WHERE repo = ? AND sampled_at < ?",
                (repo, at - RETENTION.total_seconds()),
            )

    def since(self, repo: str, start: datetime) -> list[QueueDepthSample]:
        """Observed samples at or after ``start``, oldest first; missing ticks are simply absent."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT sampled_at, depth, capped FROM merge_queue_depth"
                " WHERE repo = ? AND sampled_at >= ? ORDER BY sampled_at",
                (repo, _epoch(start)),
            ).fetchall()
        return [QueueDepthSample(datetime.fromtimestamp(at, UTC), depth, bool(capped)) for at, depth, capped in rows]
