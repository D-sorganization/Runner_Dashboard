"""Stored operator claim epochs must survive a round trip without coercion (#5561)."""

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
from coordination.claim_state import ClaimStateStore, InvalidLeaseTokenError

KEY = ("Tools", 77)
pytestmark = pytest.mark.unit


@pytest.fixture
def store(tmp_path: Path) -> Iterator[ClaimStateStore]:
    with closing(ClaimStateStore(tmp_path / "claims.sqlite3")) as claims:
        assert claims.try_acquire(*KEY, agent="codex", session="codex-1").token == 1
        yield claims


@pytest.mark.parametrize("bad", [1.5, "broken", float("inf"), 0, -1])
@pytest.mark.parametrize("action", ["read", "renew", "fenced", "release", "force", "expired", "closed"])
def test_invalid_epoch_never_authorizes_a_claim_operation(store: ClaimStateStore, bad: object, action: str) -> None:
    if action == "closed":
        assert store.release(*KEY, agent="codex", session="codex-1", token=1)
    if action == "expired":
        store._execute("UPDATE issue_claims SET expires_at = 1")
    store._execute("UPDATE issue_claims SET token = ?", (bad,))
    before = store._execute("SELECT * FROM issue_claims").fetchone()
    log = store.claim_log(*KEY)

    with pytest.raises(InvalidLeaseTokenError):
        if action == "read":
            store.read(*KEY)
        elif action == "release":
            store.release(*KEY, agent="codex", session="codex-1", token=1)
        elif action == "force":
            store.force_release(*KEY, actor="hub")
        else:
            store.try_acquire(*KEY, agent="codex", session="codex-1", expected_token=1 if action == "fenced" else None)

    assert store._execute("SELECT * FROM issue_claims").fetchone() == before
    assert store.claim_log(*KEY) == log
    assert not store._db.in_transaction


@pytest.mark.parametrize("bad", [1.5, "broken", float("inf"), b"1"])
@pytest.mark.parametrize("field", ["durable", "token", "predecessor"])
def test_invalid_epoch_is_a_read_only_audit_violation(store: ClaimStateStore, bad: object, field: str) -> None:
    assert store.try_acquire(*KEY, agent="codex", session="codex-1").renewed
    if field == "durable":
        store._execute("UPDATE issue_claims SET token = ?", (bad,))
    elif field == "token":
        store._execute("UPDATE claim_decisions SET token = ? WHERE event = 'minted'", (bad,))
    else:
        store._execute("UPDATE claim_decisions SET predecessor_token = ? WHERE event = 'renewed'", (bad,))
    log = store.claim_log(*KEY)
    audit = store.verify_claim_lineage(*KEY, limit=1)
    assert not audit.consistent and audit.violations and audit.entry_count == 2
    assert audit.minted_tokens == (() if field == "token" else (1,))
    assert store.claim_log(*KEY) == log


def test_zero_sentinels_require_integers_even_on_rejections(store: ClaimStateStore) -> None:
    other = ("Tools", 78)
    assert not store.release(*other, agent="codex", session="codex-1", token=1)
    assert store.verify_claim_lineage(*other).consistent
    assert store.try_acquire(*other, agent="codex", session="codex-1").token == 1
    assert store.verify_claim_lineage(*other).consistent
    store._execute("UPDATE claim_decisions SET token = 0.5 WHERE event = 'absent'")
    assert not store.verify_claim_lineage(*other).consistent
