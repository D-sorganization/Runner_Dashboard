"""Shadow-sample evidence for the CI-bucketing canary gate (#5305): a read-only view, no dispatch effect."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import ci_fix_shadow_buckets as shadow
import pytest
from fastapi.testclient import TestClient
from identity import Principal, require_principal

from backend.server import app

URL = "/api/remediation/ci-fix/shadow-buckets"
OPERATOR = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["remediation.dispatch"])
READER = Principal(id="ro", type="human", name="Ro", roles=["viewer"], scopes=["fleet.read"])
TEST_LOG = "FAILED tests/test_a.py::test_x - assert 1 == 2"


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "shadow.db"
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(path))
    return path


def _client(principal: Principal) -> Iterator[TestClient]:
    app.dependency_overrides[require_principal] = lambda: principal
    try:
        yield TestClient(app, headers={"X-Requested-With": "XMLHttpRequest"})
    finally:
        app.dependency_overrides.pop(require_principal, None)


@pytest.fixture
def client() -> Iterator[TestClient]:
    yield from _client(OPERATOR)


@pytest.fixture
def reader() -> Iterator[TestClient]:
    yield from _client(READER)


def _sample(run_id: int, live: str, log_text: str) -> None:
    shadow.record_shadow_sample(
        repo="Demo",
        pr_number=run_id,
        head_sha="abc1234",
        run_id=run_id,
        workflow_name="CI Standard",
        live_failure_type=live,
        log_text=log_text,
    )


def test_summary_of_an_empty_store_has_no_span_and_no_cross_tab(store: Path) -> None:
    summary = shadow.shadow_summary()
    assert summary["samples"] == 0
    assert summary["by_bucket_and_live_type"] == {}
    assert summary["first_recorded_at"] is None
    assert summary["last_recorded_at"] is None


def test_summary_cross_tabs_each_bucket_against_the_live_type(store: Path) -> None:
    _sample(1, "test", TEST_LOG)
    _sample(2, "test", TEST_LOG)
    _sample(3, "lint", TEST_LOG)  # the live classifier disagreed with the bucketer
    _sample(4, "unknown", "Process completed with exit code 1.")
    summary = shadow.shadow_summary()
    assert summary["samples"] == 4
    assert summary["classified"] == 3
    assert summary["by_bucket_and_live_type"] == {
        "test_failure": {"lint": 1, "test": 2},
        "unclassified": {"unknown": 1},
    }
    cells = sum(n for row in summary["by_bucket_and_live_type"].values() for n in row.values())
    assert cells == summary["samples"]
    assert summary["first_recorded_at"] <= summary["last_recorded_at"]


def test_endpoint_returns_the_summary_and_changes_no_sample(store: Path, client: TestClient) -> None:
    _sample(1, "test", TEST_LOG)
    first = client.get(URL)
    assert first.status_code == 200
    body: dict[str, Any] = first.json()
    assert body == shadow.shadow_summary()
    assert body["samples"] == 1
    assert set(body["by_bucket"]) == set(shadow.BUCKETS)
    assert client.get(URL).json() == body


def test_endpoint_requires_the_remediation_scope(store: Path, reader: TestClient) -> None:
    assert reader.get(URL).status_code == 403


def test_endpoint_reports_an_unreadable_store_as_unavailable(store: Path, client: TestClient) -> None:
    store.write_bytes(b"not a sqlite database, long enough to be read as a header " * 4)
    resp = client.get(URL)
    assert resp.status_code == 503
    assert "shadow" in resp.json()["detail"].lower()
    with pytest.raises(sqlite3.DatabaseError):
        shadow.shadow_summary()


def test_first_read_does_not_initialize_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, client: TestClient
) -> None:
    path = tmp_path / "missing" / "shadow #1%.db"
    monkeypatch.setenv("CI_FIX_SHADOW_BUCKET_DB", str(path))
    response = client.get(URL)
    assert response.status_code == 200
    assert response.json()["by_bucket"] == dict.fromkeys(shadow.BUCKETS, 0)
    assert not path.parent.exists()

    _sample(1, "test", TEST_LOG)
    assert path.is_file()
    assert client.get(URL).json()["samples"] == 1


def test_unrelated_store_is_unavailable_and_unchanged(store: Path, client: TestClient) -> None:
    with closing(sqlite3.connect(store)) as db:
        db.execute("CREATE TABLE other (id INTEGER)")
    before = store.read_bytes()
    assert client.get(URL).status_code == 503
    assert store.read_bytes() == before


def test_count_and_span_share_one_snapshot(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Commit another sample after the reader has acquired its first row."""
    _sample(1, "test", TEST_LOG)
    before = shadow.shadow_summary()
    connect = sqlite3.connect
    with closing(connect(store)) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        inserted = False

        def insert_during_read(cursor: sqlite3.Cursor, row: tuple[Any, ...]) -> tuple[Any, ...]:
            nonlocal inserted
            if not inserted:
                writer.execute(
                    "INSERT INTO ci_fix_shadow_buckets SELECT repo, pr_number, head_sha, 2, workflow_name, "
                    "live_failure_type, bucket, fingerprint, '2099-01-01T00:00:00Z' FROM ci_fix_shadow_buckets"
                )
                writer.commit()
                inserted = True
            return row

        def reader_connection(*args: Any, **kwargs: Any) -> sqlite3.Connection:
            reader = connect(*args, **kwargs)
            reader.row_factory = insert_during_read
            return reader

        with monkeypatch.context() as patch:
            patch.setattr(sqlite3, "connect", reader_connection)
            assert shadow.shadow_summary() == before
        assert inserted
    after = shadow.shadow_summary()
    assert after["samples"] == 2
    assert after["last_recorded_at"] == "2099-01-01T00:00:00Z"


def test_summary_connection_refuses_writes(store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _sample(1, "test", TEST_LOG)
    connect = sqlite3.connect

    def probe_access(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        reader = connect(*args, **kwargs)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("DELETE FROM ci_fix_shadow_buckets WHERE 0")
        return reader

    monkeypatch.setattr(sqlite3, "connect", probe_access)
    assert shadow.shadow_summary()["samples"] == 1
