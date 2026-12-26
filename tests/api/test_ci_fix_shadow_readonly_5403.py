"""Shadow evidence reads never create or mutate the sample store (#5403).

The read-only summary must see a missing store as empty without touching the filesystem,
open existing stores read-only (an unrelated or corrupt database surfaces the endpoint's
503 with its schema untouched), and take counts and span from one snapshot. The write
path's first-use initialisation stays exactly as it was.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import ci_fix_shadow_buckets as shadow
import pytest
from fastapi.testclient import TestClient
from identity import Principal, require_principal

from backend.server import app

URL = "/api/remediation/ci-fix/shadow-buckets"
OPERATOR = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])
TEST_LOG = "FAILED tests/test_a.py::test_x - assert 1 == 2"
INJECTED_RECORDED_AT = "1970-01-01T00:00:00+00:00"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "nested" / "shadow.db"
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(path))
    return path


@pytest.fixture
def client() -> Iterator[TestClient]:
    app.dependency_overrides[require_principal] = lambda: OPERATOR
    try:
        yield TestClient(app, headers={"X-Requested-With": "XMLHttpRequest"})
    finally:
        app.dependency_overrides.pop(require_principal, None)


def _record(run_id: int) -> None:
    shadow.record_shadow_sample(
        repo="Demo",
        pr_number=run_id,
        head_sha="abc1234",
        run_id=run_id,
        workflow_name="CI Standard",
        live_failure_type="test",
        log_text=TEST_LOG,
    )


def _table_names(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_missing_store_reads_as_empty_without_touching_the_filesystem(store: Path) -> None:
    summary = shadow.shadow_summary()

    assert summary["samples"] == 0
    assert summary["by_bucket"] == dict.fromkeys(shadow.BUCKETS, 0)
    assert summary["by_bucket_and_live_type"] == {}
    assert summary["first_recorded_at"] is None
    assert summary["last_recorded_at"] is None
    assert not store.exists()
    assert not store.parent.exists()


def test_endpoint_on_a_missing_store_returns_the_empty_summary_and_creates_nothing(
    store: Path, client: TestClient
) -> None:
    resp = client.get(URL)

    assert resp.status_code == 200
    assert resp.json()["samples"] == 0
    assert not store.exists()
    assert not store.parent.exists()


def test_unrelated_database_raises_without_gaining_the_sample_schema(store: Path) -> None:
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db:
        db.execute("CREATE TABLE widgets (id INTEGER PRIMARY KEY, note TEXT)")
        db.execute("INSERT INTO widgets VALUES (7, 'mine')")
        db.commit()

    with pytest.raises(sqlite3.Error):
        shadow.shadow_summary()

    assert _table_names(store) == {"widgets"}
    with closing(sqlite3.connect(store)) as db:
        assert db.execute("SELECT note FROM widgets WHERE id = 7").fetchone() == ("mine",)


def test_endpoint_maps_an_unrelated_database_to_503_without_schema_changes(store: Path, client: TestClient) -> None:
    store.parent.mkdir(parents=True)
    with closing(sqlite3.connect(store)) as db:
        db.execute("CREATE TABLE widgets (id INTEGER)")

    resp = client.get(URL)

    assert resp.status_code == 503
    assert "shadow" in resp.json()["detail"].lower()
    assert _table_names(store) == {"widgets"}


def test_corrupt_store_raises_and_its_bytes_stay_untouched(store: Path) -> None:
    store.parent.mkdir(parents=True)
    blob = b"not a sqlite database, long enough to be read as a header " * 4
    store.write_bytes(blob)

    with pytest.raises(sqlite3.DatabaseError):
        shadow.shadow_summary()

    assert store.read_bytes() == blob


def test_store_deleted_between_stat_and_connect_reads_as_empty(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(1)
    real_connect_reader = shadow._connect_reader

    def deleting_connect_reader() -> sqlite3.Connection:
        store.unlink()
        return real_connect_reader()

    monkeypatch.setattr(shadow, "_connect_reader", deleting_connect_reader)

    summary = shadow.shadow_summary()

    assert summary["samples"] == 0
    assert summary["first_recorded_at"] is None
    assert not store.exists()


def test_first_write_still_initialises_directories_schema_and_rows(store: Path) -> None:
    _record(1)

    assert store.exists()
    assert "ci_fix_shadow_buckets" in _table_names(store)
    assert shadow.shadow_summary()["samples"] == 1


def _inject_one_old_sample(path: Path) -> None:
    """Writer-side insert of a sample older than every recorded one, via the write path's schema."""
    row = (
        "demo",
        999,
        "abc1234",
        999,
        "CI Standard",
        "test",
        "test_failure",
        "injected1234567890",
        INJECTED_RECORDED_AT,
    )
    with closing(sqlite3.connect(path)) as db:
        db.execute("INSERT OR IGNORE INTO ci_fix_shadow_buckets VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", row)


class _SpyConnection:
    """Forwards one connection's SQL to a sink and injects a concurrent write after the grouped read."""

    def __init__(self, db: sqlite3.Connection, path: Path, sink: list[str]) -> None:
        self._db = db
        self._path = path
        self._sink = sink
        self.injected = 0
        self.targets: list[Any] = []

    def execute(self, sql: str, *args: Any, **kwargs: Any) -> Any:
        result = self._db.execute(sql, *args, **kwargs)
        if sql.lstrip().upper().startswith("SELECT"):
            self._sink.append(sql)
        if "GROUP BY" in sql and self.injected == 0:
            self.injected += 1
            _inject_one_old_sample(self._path)
        return result

    def close(self) -> None:
        self._db.close()


def test_summary_reads_counts_and_span_from_one_snapshot(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store.parent.mkdir(parents=True)
    _record(1)
    _record(2)
    statements: list[str] = []
    holder: dict[str, _SpyConnection] = {}
    real_connect = sqlite3.connect

    def spy(target: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        db = real_connect(target, *args, **kwargs)
        spy_conn = _SpyConnection(db, store, statements)
        spy_conn.targets.append(target)
        holder.setdefault("conn", spy_conn)
        return spy_conn  # type: ignore[return-value]

    monkeypatch.setattr(shadow.sqlite3, "connect", spy)
    summary = shadow.shadow_summary()

    assert holder["conn"].injected == 1, "the concurrent write never interleaved with the read"
    # A single read statement is snapshot-consistent by construction; two autocommit reads are not.
    assert len(statements) == 1, f"summary issued {len(statements)} statements: {statements}"
    assert "COUNT(*)" in statements[0] and "MIN(recorded_at)" in statements[0]
    target = str(holder["conn"].targets[0])
    assert target.startswith("file:") and "mode=ro" in target, f"store opened writable: {target}"
    assert unquote(store.resolve().as_posix()) in unquote(target)
    assert summary["samples"] == 2
    assert summary["first_recorded_at"] is not None
    assert summary["first_recorded_at"] > INJECTED_RECORDED_AT, "span saw a row the counts did not"


def test_summary_never_writes_even_when_the_file_is_writable(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _record(1)
    digest_before = store.read_bytes()
    mtime_before = store.stat().st_mtime_ns

    real_connect = sqlite3.connect
    opened: list[Any] = []

    def spy(target: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        opened.append((target, kwargs.get("uri"), kwargs.get("mode")))
        return real_connect(target, *args, **kwargs)

    monkeypatch.setattr(shadow.sqlite3, "connect", spy)
    assert shadow.shadow_summary()["samples"] == 1

    assert store.read_bytes() == digest_before
    assert store.stat().st_mtime_ns == mtime_before
    assert opened and all(str(t).startswith("file:") and "mode=ro" in str(t) for t, _, _ in opened)


def test_concurrent_recording_keeps_every_summary_internally_consistent(store: Path) -> None:
    _record(1)
    _record(2)
    stop = threading.Event()
    writer_done = threading.Event()

    def writer() -> None:
        for run_id in range(3, 23):
            if stop.is_set():
                break
            _record(run_id)
        writer_done.set()

    def invariants(summary: dict[str, Any]) -> None:
        assert sum(summary["by_bucket"].values()) == summary["samples"]
        assert sum(c for row in summary["by_bucket_and_live_type"].values() for c in row.values()) == summary["samples"]
        assert summary["classified"] == summary["samples"] - summary["by_bucket"][shadow.UNCLASSIFIED]
        if summary["samples"]:
            assert summary["first_recorded_at"] <= summary["last_recorded_at"]

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(10):
            invariants(shadow.shadow_summary())
    finally:
        stop.set()
        thread.join(timeout=60)
    final = shadow.shadow_summary()
    invariants(final)
    assert final["samples"] >= 2
