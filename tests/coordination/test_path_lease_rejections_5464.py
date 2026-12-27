"""Rejected mutations remain attributable after the path lease changes hands (#5464)."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import path_lease_store
import pytest
from path_lease_store import LeaseConflictError, PathLeaseStore

KEY = ("Runner_Dashboard", "pr:5464")


@pytest.mark.parametrize("operation", ["renew", "release"])
@pytest.mark.parametrize("reason", ["conflicting_owner", "released", "stale_token"])
def test_refused_mutation_is_durable_and_names_the_presented_generation(
    tmp_path: Path, operation: str, reason: str
) -> None:
    path = tmp_path / "leases.db"
    with closing(PathLeaseStore(path)) as store:
        first = store.acquire(*KEY, "lane-a", 60)
        caller = "lane-b" if reason == "conflicting_owner" else first.owner
        if reason != "conflicting_owner":
            store.release(first.lease_id, first.owner)
        if reason == "stale_token":
            second = store.acquire(*KEY, "lane-b", 60)
            store.release(second.lease_id, second.owner)
            store.acquire(*KEY, "lane-a", 60)
        before = store.check(*KEY)
        history = store.claim_log(*KEY)
        with pytest.raises(LeaseConflictError):
            if operation == "renew":
                store.renew(first.lease_id, caller, 3600)
            else:
                store.release(first.lease_id, caller)

    with closing(PathLeaseStore(path)) as reader:
        assert reader.check(*KEY) == before
        entries = reader.claim_log(*KEY)
        assert len(entries) == len(history) + 1
        *prior, rejection = entries
        assert prior == history
        assert rejection["event"] == operation
        assert rejection["outcome"] == "rejected"
        assert rejection["reason"] == reason
        assert rejection["owner"] == caller
        assert rejection["lease_id"] == first.lease_id
        assert rejection["epoch"] == first.epoch


def test_expiry_refuses_renewal_but_allows_current_holder_to_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(path_lease_store, "time", SimpleNamespace(time=lambda: now))
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        lease = store.acquire(*KEY, "lane-a", 60)
        now = lease.expires_at
        with pytest.raises(LeaseConflictError):
            store.renew(lease.lease_id, lease.owner, 60)
        assert store.check(*KEY) is None
        store.release(lease.lease_id, lease.owner)
        assert [(e["event"], e["outcome"], e["reason"]) for e in store.claim_log(*KEY)] == [
            ("minted", "accepted", None),
            ("renew", "rejected", "lease_expired"),
            ("released", "accepted", None),
        ]


def test_unknown_id_and_invalid_input_cannot_create_lease_history(tmp_path: Path) -> None:
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        lease = store.acquire(*KEY, "lane-a", 60)
        history = store.claim_log(*KEY)
        with pytest.raises(LeaseConflictError, match="no lease"):
            store.release("unknown", lease.owner)
        with pytest.raises(LeaseConflictError, match="no lease"):
            store.renew("unknown", lease.owner, 60)
        with pytest.raises(ValueError):
            store.renew(lease.lease_id, "other", 0)
        assert store.claim_log(*KEY) == history
        assert store.check(*KEY) == lease


def test_expired_predecessor_is_logged_only_against_its_own_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 100.0
    monkeypatch.setattr(path_lease_store, "time", SimpleNamespace(time=lambda: now))
    other_key = (KEY[0], "issue:5464")
    with closing(PathLeaseStore(tmp_path / "leases.db")) as store:
        first = store.acquire(*KEY, "lane-a", 60)
        store.release(first.lease_id, first.owner)
        prior = store.acquire(*KEY, "lane-b", 60)
        now = prior.expires_at
        live = store.acquire(*KEY, "lane-c", 60)
        store.acquire(*other_key, prior.owner, 60)
        other_history = store.claim_log(*other_key)

        with pytest.raises(LeaseConflictError, match="no lease"):
            store.release(prior.lease_id, prior.owner)

        assert store.check(*KEY) == live
        assert store.claim_log(*other_key) == other_history
        rejection = store.claim_log(*KEY, limit=1)[0]
        assert (rejection["outcome"], rejection["reason"]) == ("rejected", "stale_token")
        assert (rejection["lease_id"], rejection["epoch"]) == (prior.lease_id, 2)
