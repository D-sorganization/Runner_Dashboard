"""Shared lease table claim semantics (Panel th_70cbb5fe6df8, issue #5278).

One shared table replaces per-host lease files: exactly one live holder per
PR lane, an expired lease can be reclaimed, and only the holder can release.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
for _sub in ("backend", "scripts"):
    if str(_REPO_ROOT / _sub) not in sys.path:
        sys.path.insert(0, str(_REPO_ROOT / _sub))

from coordination.shared_lease_table import SharedLeaseTable  # noqa: E402


@pytest.fixture()
def table(tmp_path: Path) -> SharedLeaseTable:
    return SharedLeaseTable(tmp_path / "leases.db")


def test_second_live_claim_is_refused(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert not table.claim("Repo#1", "host-b", ttl_seconds=60, now=1010.0)
    assert table.holder("Repo#1", now=1010.0) == "host-a"


def test_expired_lease_can_be_reclaimed(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert table.claim("Repo#1", "host-b", ttl_seconds=60, now=1061.0)
    assert table.holder("Repo#1", now=1061.0) == "host-b"


def test_only_holder_can_release(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert not table.release("Repo#1", "host-b", now=1010.0)
    assert table.holder("Repo#1", now=1010.0) == "host-a"
    assert table.release("Repo#1", "host-a", now=1010.0)
    assert table.holder("Repo#1", now=1010.0) is None


def test_distinct_prs_do_not_collide(table: SharedLeaseTable) -> None:
    assert table.claim("Repo#1", "host-a", ttl_seconds=60, now=1000.0)
    assert table.claim("Repo#2", "host-b", ttl_seconds=60, now=1000.0)
