"""Store contract: issue keys stay inside SQLite's signed 64-bit range (#5485).

SQLite INTEGER is signed 64-bit, so a key above ``2**63 - 1`` cannot be bound at
all (the driver raises OverflowError mid-transaction, surfacing as an HTTP 500),
and an ``int()`` coercion would let ``True``/``"1"``/``1.5`` select job ``1``.
Both stores — ``ClaimStateStore._key`` and ``JobBoardRows._job_key`` — must
raise ``ValueError`` before binding a key, keep the largest positive SQLite
integer usable, and preserve the issue/pr key separation (#5301).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from coordination import claim_state
from coordination.job_board_rows import JobLeaseRow

MAX_SQLITE_INTEGER = 2**63 - 1
OVERSIZED = MAX_SQLITE_INTEGER + 1


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> claim_state.ClaimStateStore:
    monkeypatch.setenv("CLAIM_STATE_DB", str(tmp_path / "claim_state.sqlite3"))
    claim_state.reset_claim_state_store()
    yield claim_state.get_store()
    claim_state.reset_claim_state_store()


@pytest.mark.unit
def test_claim_store_read_rejects_oversized_issue(store: claim_state.ClaimStateStore) -> None:
    with pytest.raises(ValueError, match="issue"):
        store.read("Tools", OVERSIZED)


@pytest.mark.unit
def test_claim_store_acquire_rejects_oversized_issue(store: claim_state.ClaimStateStore) -> None:
    with pytest.raises(ValueError, match="issue"):
        store.try_acquire("Tools", OVERSIZED, agent="codex", session="codex-1")
    # Nothing was written for the neighbouring valid key either.
    assert store.read("Tools", MAX_SQLITE_INTEGER) is None


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, False, "1", 1.0, 1.5, 0, -1, None, float("nan"), float("inf")])
def test_claim_store_reforges_no_issue_one(store: claim_state.ClaimStateStore, forged: object) -> None:
    with pytest.raises(ValueError, match="issue"):
        store.read("Tools", forged)
    with pytest.raises(ValueError, match="issue"):
        store.try_acquire("Tools", forged, agent="codex", session="codex-1")


@pytest.mark.unit
def test_claim_store_accepts_the_largest_sqlite_issue(store: claim_state.ClaimStateStore) -> None:
    acquired = store.try_acquire("Tools", MAX_SQLITE_INTEGER, agent="codex", session="codex-max")
    assert acquired.acquired
    row = store.read("Tools", MAX_SQLITE_INTEGER)
    assert row is not None and row.issue == MAX_SQLITE_INTEGER


@pytest.mark.unit
def test_issue_and_pr_keys_stay_separate_at_the_boundary(store: claim_state.ClaimStateStore) -> None:
    assert store.try_acquire("Tools", 12, agent="codex", session="codex-12", kind="issue").acquired
    assert store.try_acquire("Tools", 12, agent="codex", session="codex-pr", kind="pr").acquired
    issue_row = store.read("Tools", 12, kind="issue")
    pr_row = store.read("Tools", 12, kind="pr")
    assert issue_row is not None and issue_row.session == "codex-12"
    assert pr_row is not None and pr_row.session == "codex-pr"


@pytest.mark.unit
@pytest.mark.parametrize("forged", [True, False, "1", 1.0, 1.5, 0, -1])
def test_job_key_never_coerces_into_issue_one(store: claim_state.ClaimStateStore, forged: object) -> None:
    """A coerced key would move the real job-1 fence/lease; it must raise instead."""
    store.try_acquire("Tools", 1, agent="codex", session="codex-1")
    first = store.mint_fence("Tools", 1)
    assert first == 1

    with pytest.raises(ValueError, match="issue"):
        store.mint_fence("Tools", forged)
    with pytest.raises(ValueError, match="issue"):
        store.current_fence("Tools", forged)
    with pytest.raises(ValueError, match="issue"):
        store.get_job_lease("Tools", forged)
    with pytest.raises(ValueError, match="issue"):
        store.put_job_lease(
            JobLeaseRow(
                repo="Tools",
                issue=forged,  # type: ignore[arg-type]
                agent="codex",
                session="codex-forged",
                fence=99,
                expires_at=1_800_000_000.0,
                ttl_hours=2.0,
            )
        )

    # Job 1 is untouched: same fence, same lease space.
    assert store.current_fence("Tools", 1) == first
    assert store.get_job_lease("Tools", 1) is None


@pytest.mark.unit
def test_job_key_accepts_the_largest_sqlite_issue(store: claim_state.ClaimStateStore) -> None:
    assert store.mint_fence("Tools", MAX_SQLITE_INTEGER) == 1
    assert store.current_fence("Tools", MAX_SQLITE_INTEGER) == 1
    with pytest.raises(ValueError, match="issue"):
        store.mint_fence("Tools", OVERSIZED)
    assert store.current_fence("Tools", MAX_SQLITE_INTEGER) == 1
