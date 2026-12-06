"""SQLite/WAL lease and event-claim store for the auto-arm worker (#4919)."""

from __future__ import annotations

from pathlib import Path

from auto_arm_store import AutoArmStore


def test_one_lease_per_action_type(tmp_path: Path) -> None:
    store = AutoArmStore(tmp_path / "auto_arm.db")
    assert store.acquire_lease("arm", "proc-a", now=1.0) is True
    assert store.acquire_lease("arm", "proc-b", now=1.0) is False
    assert store.acquire_lease("retoggle", "proc-b", now=1.0) is True
    store.release_lease("arm", "proc-a")
    assert store.acquire_lease("arm", "proc-b", now=1.0) is True


def test_event_claim_is_idempotent(tmp_path: Path) -> None:
    store = AutoArmStore(tmp_path / "auto_arm.db")
    assert store.claim_event("d1:10", repo="D-sorganization/Runner_Dashboard", pr=10, head_sha="a" * 40, action="arm")
    assert (
        store.claim_event("d1:10", repo="D-sorganization/Runner_Dashboard", pr=10, head_sha="a" * 40, action="arm")
        is False
    )
