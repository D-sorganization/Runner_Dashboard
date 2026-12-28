"""Single claim log for the durable operator claim table (#5278).

#5279/#5326/#5347/#5350 gave ``backend/path_lease_store.py`` the shared-table
contract (never-deleted row per key, monotonic epoch, append-only claim log,
stale-read CAS) and served it over HTTP. The other claim authority the lane-claim
ritual runs through -- ``claim_state.issue_claims``, behind
``POST /api/coordination/claims`` -- has the atomic upsert and derived expiry but
kept no claim log, so a refused claim left no durable per-key record and the epoch
invariant could not be audited from the table. These tests pin the log and the
verifier that recomputes its verdict; holder-visible results are unchanged.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from coordination import claim_state

REPO = "Tools"
ISSUE = 77
CALLER = ("codex", "codex-1")
_MINTS = ("minted", "reclaimed")


def _store(tmp_path: Path) -> claim_state.ClaimStateStore:
    return claim_state.ClaimStateStore(tmp_path / "claims.sqlite3")


def _entries(
    store: claim_state.ClaimStateStore, *, outcome: str | None = None, kind: str = "issue"
) -> list[dict[str, object]]:
    entries = store.claim_log(REPO, ISSUE, kind=kind)
    return entries if outcome is None else [entry for entry in entries if entry["outcome"] == outcome]


def _expire(store: claim_state.ClaimStateStore) -> None:
    """Force the live row's deadline into the past instead of waiting on the wall clock."""
    store._execute(
        "UPDATE issue_claims SET expires_at = 1 WHERE repo = ? AND kind = 'issue' AND issue = ?",
        (REPO.casefold(), ISSUE),
    )


@pytest.mark.unit
def test_claim_log_and_lineage_are_empty_before_any_decision(tmp_path: Path) -> None:
    """Reading an untouched key returns nothing, reads clean, and creates no claim row."""
    store = _store(tmp_path)
    assert store.claim_log(REPO, ISSUE) == [] and store.read(REPO, ISSUE) is None
    assert store.claim_log(REPO, ISSUE, kind="pr") == []
    audit = store.verify_claim_lineage(REPO, 999)
    assert audit.consistent is True and audit.entry_count == 0 and audit.minted_tokens == ()


@pytest.mark.unit
def test_mint_then_renewal_are_logged_in_order(tmp_path: Path) -> None:
    """Accepted decisions append oldest-first, one entry per decision."""
    store = _store(tmp_path)
    agent, session = CALLER
    first = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    second = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    assert second.renewed and second.token == first.token

    entries = _entries(store)
    assert [(entry["event"], entry["outcome"], entry["token"]) for entry in entries] == [
        ("minted", "accepted", 1),
        ("renewed", "accepted", 1),
    ]
    assert (entries[0]["predecessor_token"], entries[1]["predecessor_token"]) == (0, 1)


@pytest.mark.unit
def test_two_holders_racing_one_pr_log_exactly_one_accepted_mint(tmp_path: Path) -> None:
    """Issue acceptance item 1 on this table: one claim, and the loser is recorded."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session, kind="pr")
    blocked = store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1", kind="pr")
    assert not blocked.acquired and blocked.holder_agent == agent

    assert [entry["event"] for entry in _entries(store, outcome="accepted", kind="pr")] == ["minted"]
    rejected = _entries(store, outcome="rejected", kind="pr")
    assert [entry["event"] for entry in rejected] == ["held"]
    assert rejected[0]["agent"] == "cursor" and rejected[0]["token"] == 1
    assert rejected[0]["abandoned_agent"] == agent and rejected[0]["abandoned_session"] == session


@pytest.mark.unit
def test_expired_reclaim_logs_the_abandoned_generation(tmp_path: Path) -> None:
    """Issue acceptance item 2: reclaim mints the next epoch and records what it replaced."""
    store = _store(tmp_path)
    agent, session = CALLER
    first = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    _expire(store)
    reclaimed = store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
    assert reclaimed.acquired and reclaimed.token == first.token + 1

    mints = [entry for entry in _entries(store) if entry["event"] in _MINTS]
    assert [entry["token"] for entry in mints] == [1, 2]
    assert mints[1]["predecessor_token"] == 1 and mints[1]["reason"] == "expired"
    assert mints[1]["abandoned_agent"] == agent and mints[1]["abandoned_session"] == session


@pytest.mark.unit
def test_release_then_reclaim_never_rewinds_the_epoch(tmp_path: Path) -> None:
    """Falsifier: releasing keeps the row, so the next claim is epoch 2, never epoch 1 again."""
    store = _store(tmp_path)
    agent, session = CALLER
    first = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    assert store.release(REPO, ISSUE, agent=agent, session=session) is True
    assert store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1").token == first.token + 1

    mints = [entry for entry in _entries(store) if entry["event"] in _MINTS]
    assert [entry["token"] for entry in mints] == [1, 2]
    assert mints[1]["predecessor_token"] == 1 and mints[1]["reason"] == "released"
    assert mints[1]["abandoned_agent"] == agent
    assert store.verify_claim_lineage(REPO, ISSUE).consistent is True


@pytest.mark.unit
@pytest.mark.parametrize("forced", [False, True], ids=["holder", "hub"])
@pytest.mark.parametrize("tokened", [False, True], ids=["legacy", "tokened"])
def test_holder_cannot_release_a_closed_epoch_again(tmp_path: Path, forced: bool, tokened: bool) -> None:
    """A retry on another connection must not rewrite the retained row or count a second close."""
    agent, session = CALLER
    with closing(_store(tmp_path)) as first, closing(_store(tmp_path)) as retry:
        epoch = first.try_acquire(REPO, ISSUE, agent=agent, session=session).token
        if forced:
            assert first.force_release(REPO, ISSUE, actor="hub") == epoch
        else:
            assert first.release(REPO, ISSUE, agent=agent, session=session, token=epoch)

        query = "SELECT * FROM issue_claims WHERE kind = 'issue'"
        closed = first._execute(query).fetchone()
        assert closed is not None
        assert not retry.release(REPO, ISSUE, agent=agent, session=session, token=epoch if tokened else None)
        assert first._execute(query).fetchone() == closed
        assert [(e["event"], e["outcome"], e["token"]) for e in _entries(first)] == [
            ("minted", "accepted", epoch),
            ("force_released" if forced else "released", "accepted", epoch),
            ("already_released", "rejected", epoch),
        ]
        assert retry.try_acquire(REPO, ISSUE, agent=agent, session=session).token == epoch + 1
        assert first.verify_claim_lineage(REPO, ISSUE).consistent


@pytest.mark.unit
def test_release_of_a_key_never_claimed_is_logged_as_rejected(tmp_path: Path) -> None:
    """A release that frees nothing is still a decision, so it belongs on the log."""
    store = _store(tmp_path)
    agent, session = CALLER
    assert store.release(REPO, ISSUE, agent=agent, session=session) is False
    assert [entry["event"] for entry in _entries(store, outcome="rejected")] == ["absent"]
    assert store.read(REPO, ISSUE) is None


@pytest.mark.unit
def test_foreign_holder_release_is_refused_and_logged(tmp_path: Path) -> None:
    """A release by a non-holder is a rejected decision, never a silent success."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    assert store.release(REPO, ISSUE, agent="jules", session="jules-1") is False

    rejected = _entries(store, outcome="rejected")
    assert [entry["event"] for entry in rejected] == ["foreign_holder"]
    assert rejected[0]["token"] == 1 and rejected[0]["abandoned_agent"] == agent
    held = store.read(REPO, ISSUE)
    assert held is not None and held.agent == agent and held.token == 1


@pytest.mark.unit
def test_stale_token_release_is_refused_and_logged(tmp_path: Path) -> None:
    """Issue acceptance item 3 on this table: a superseded epoch cannot free the live lease."""
    store = _store(tmp_path)
    agent, session = CALLER
    old = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    _expire(store)
    live = store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
    assert live.token == old.token + 1

    assert store.release(REPO, ISSUE, agent="cursor", session="cursor-1", token=old.token) is False
    rejected = _entries(store, outcome="rejected")
    assert [entry["event"] for entry in rejected] == ["stale_token"]
    assert rejected[0]["token"] == live.token and str(old.token) in str(rejected[0]["reason"])
    held = store.read(REPO, ISSUE)
    assert held is not None and held.token == live.token

    assert store.release(REPO, ISSUE, agent="cursor", session="cursor-1", token=live.token) is True
    assert [entry["event"] for entry in _entries(store)] == ["minted", "reclaimed", "stale_token", "released"]


@pytest.mark.unit
def test_a_lost_takeover_race_is_logged_as_stale_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A compare-and-set that lost to a committed replacement is recorded, not swallowed."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    _expire(store)
    real_is_expired = claim_state.is_expired
    key = store._key(REPO, ISSUE)
    injected = {"done": False}

    def racing_is_expired(expires_at: object, *, now: float) -> bool:
        expired = real_is_expired(expires_at, now=now)
        if expired and not injected["done"]:
            injected["done"] = True
            # Stands in for a writer that committed a replacement lease between
            # this transaction's read and its compare-and-set update.
            store._execute(
                "UPDATE issue_claims SET agent = 'cursor', session = 'cursor-1'"
                " WHERE repo = ? AND kind = ? AND issue = ?",
                key,
            )
        return expired

    monkeypatch.setattr(claim_state, "is_expired", racing_is_expired)
    assert not store.try_acquire(REPO, ISSUE, agent="jules", session="jules-1").acquired

    rejected = _entries(store, outcome="rejected")
    assert [entry["event"] for entry in rejected] == ["stale_read"]
    assert rejected[0]["agent"] == "jules" and rejected[0]["token"] == 1
    # A lost compare-and-set raises no epoch: the row is still at the read epoch.
    token_row = store._execute("SELECT token FROM issue_claims WHERE repo = ? AND kind = ? AND issue = ?", key)
    assert int(token_row.fetchone()["token"]) == 1


@pytest.mark.unit
def test_issue_and_pr_key_spaces_log_independent_lineages(tmp_path: Path) -> None:
    """issue #N and pr #N are different keys: each keeps its own epoch and log."""
    store = _store(tmp_path)
    agent, session = CALLER
    assert store.try_acquire(REPO, ISSUE, agent=agent, session=session).token == 1
    assert store.try_acquire(REPO, ISSUE, agent="other", session="other-1", kind="pr").token == 1

    assert [entry["event"] for entry in store.claim_log(REPO, ISSUE)] == ["minted"]
    assert [entry["event"] for entry in store.claim_log(REPO, ISSUE, kind="pr")] == ["minted"]
    assert store.verify_claim_lineage(REPO, ISSUE).minted_tokens == (1,)
    assert store.verify_claim_lineage(REPO, ISSUE, kind="pr").minted_tokens == (1,)


@pytest.mark.unit
def test_lineage_verdict_is_consistent_after_a_real_sequence(tmp_path: Path) -> None:
    """The audit reads clean only when it recomputes a real one-mint-per-epoch lineage."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    _expire(store)
    live = store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
    store.release(REPO, ISSUE, agent="cursor", session="cursor-1", token=live.token)

    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is True and audit.violations == ()
    assert audit.minted_tokens == (1, 2) and audit.entry_count == 3


@pytest.mark.unit
def test_forged_double_mint_on_one_predecessor_is_detected(tmp_path: Path) -> None:
    """A forged record claiming a second mint of epoch 2 must not read as clean."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    _expire(store)
    store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
    assert store.verify_claim_lineage(REPO, ISSUE).consistent is True

    store._execute(
        "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
        " predecessor_token, abandoned_agent, abandoned_session, reason, at)"
        " VALUES (?, 'issue', ?, 'reclaimed', 'accepted', 'forger', 'forger-1', 2, 1, 'cursor',"
        " 'cursor-1', 'expired', 1.0)",
        (REPO.casefold(), ISSUE),
    )
    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False
    assert any("predecessor 1" in violation for violation in audit.violations)


@pytest.mark.unit
def test_forged_epoch_gap_and_unminted_renewal_are_detected(tmp_path: Path) -> None:
    """Rewritten epochs and a renewal that was never minted both break the verdict."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    store._execute("UPDATE claim_decisions SET token = 5 WHERE event = 'renewed'")
    store._execute(
        "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
        " predecessor_token, abandoned_agent, abandoned_session, reason, at)"
        " VALUES (?, 'issue', ?, 'reclaimed', 'accepted', ?, ?, 4, 1, ?, ?, 'expired', 2.0)",
        (REPO.casefold(), ISSUE, agent, session, agent, session),
    )

    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False and audit.minted_tokens == (1, 4)
    assert any("rise by one" in violation for violation in audit.violations)
    assert any("never minted" in violation for violation in audit.violations)


_BAD_CALLS = {
    "limit": lambda store, bad: store.claim_log(REPO, ISSUE, limit=bad),
    "issue": lambda store, bad: store.claim_log(REPO, bad),
    "kind": lambda store, bad: store.claim_log(REPO, ISSUE, kind=bad),
}


@pytest.mark.unit
@pytest.mark.parametrize(
    ("field", "bad"),
    [("limit", value) for value in (True, False, 0, -1, 1.5, float("nan"), float("inf"), "2", 1001)]
    + [("issue", value) for value in (True, 77.0, "77", 0, -3, float("nan"))]
    + [("kind", value) for value in ("", "branch", "ISSUE!", None, 1)],
)
def test_invalid_claim_log_argument_is_refused_before_any_read(tmp_path: Path, field: str, bad: object) -> None:
    """The log reader validates its key and page size before touching the table."""
    store = _store(tmp_path)
    with pytest.raises(ValueError, match=field):
        _BAD_CALLS[field](store, bad)


@pytest.mark.unit
def test_a_rejected_read_writes_no_decision(tmp_path: Path) -> None:
    """Validation failures are not claim decisions: nothing reaches the log."""
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    with pytest.raises(ValueError):
        store.claim_log(REPO, ISSUE, limit=0)
    assert [entry["event"] for entry in _entries(store)] == ["minted"]


_LEGACY_ROW = (
    "INSERT INTO issue_claims (repo, kind, issue, agent, session, state, updated_at, expires_at, token)"
    " VALUES (?, 'issue', ?, 'legacy', 'legacy-1', 'held', 1.0, 1.0e12, 3)"
)


def _pre_upgrade_database(tmp_path: Path) -> Path:
    """A database from before #5278: a live claimed row and no claim log at all."""
    path = tmp_path / "claims.sqlite3"
    store = claim_state.ClaimStateStore(path)
    store._execute("DROP TABLE claim_decisions")
    store._execute(_LEGACY_ROW, (REPO.casefold(), ISSUE))
    store.close()
    return path


@pytest.mark.unit
def test_upgrade_seeds_a_baseline_for_a_pre_existing_row(tmp_path: Path) -> None:
    """A pre-#5278 lease is healthy history, not corruption: the log starts at a baseline."""
    upgraded = claim_state.ClaimStateStore(_pre_upgrade_database(tmp_path))

    audit = upgraded.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is True and audit.violations == ()
    assert [entry["event"] for entry in _entries(upgraded)] == ["baseline"]
    assert _entries(upgraded)[0]["token"] == 3

    renew = upgraded.try_acquire(REPO, ISSUE, agent="legacy", session="legacy-1")
    assert renew.renewed and renew.token == 3
    assert upgraded.verify_claim_lineage(REPO, ISSUE).consistent is True

    _expire(upgraded)
    reclaim = upgraded.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
    assert reclaim.acquired and reclaim.token == 4
    assert upgraded.release(REPO, ISSUE, agent="cursor", session="cursor-1") is True

    after = upgraded.verify_claim_lineage(REPO, ISSUE)
    assert after.consistent is True and after.violations == ()
    assert after.minted_tokens == (4,)


@pytest.mark.unit
def test_lineage_scan_reads_past_one_page_of_entries(tmp_path: Path) -> None:
    """A long log is fully scanned, so early mints outside the newest page never look forged."""
    store = _store(tmp_path)
    for index in range(4):
        store.try_acquire(REPO, ISSUE, agent=f"a{index}", session=f"s{index}", reserve_ttl_s=0.001)
        _expire(store)
    store.release(REPO, ISSUE, agent="a3", session="s3")

    total = len(store.claim_log(REPO, ISSUE))
    assert total == 5
    audit = store.verify_claim_lineage(REPO, ISSUE, limit=2)
    assert audit.consistent is True and audit.violations == ()
    assert audit.entry_count == total and audit.minted_tokens == (1, 2, 3, 4)


@pytest.mark.unit
def test_capped_lineage_scan_fail_closes_without_a_fabricated_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#5444: a scan stopped by the hard entry cap is incomplete, never a clean verdict.

    The fourth epoch is still held, so its live row exists outside the
    truncated prefix. Bullet 3: a cap-truncated log must report the
    incomplete-scan violation only -- never a token mismatch fabricated from
    a mint the scan never read.
    """
    store = _store(tmp_path)
    for index in range(3):
        store.try_acquire(REPO, ISSUE, agent=f"a{index}", session=f"s{index}", reserve_ttl_s=0.001)
        _expire(store)
    store.try_acquire(REPO, ISSUE, agent="a3", session="s3")
    assert store.verify_claim_lineage(REPO, ISSUE).consistent is True

    cap = 2
    monkeypatch.setattr(claim_state, "_LINEAGE_MAX_ENTRIES", cap)
    audit = store.verify_claim_lineage(REPO, ISSUE, limit=1)

    assert audit.consistent is False
    assert audit.violations == (f"claim log scan stopped at {cap} entries; the verdict is incomplete",)
    assert audit.entry_count == cap + 1
    assert audit.minted_tokens == (1, 2, 3)


@pytest.mark.unit
@pytest.mark.parametrize("release_last", [False, True], ids=["held", "released"])
def test_capped_lineage_reports_only_an_incomplete_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release_last: bool
) -> None:
    """Neither a held nor a released fourth epoch can be checked against the truncated prefix."""
    agent, session = CALLER
    with closing(_store(tmp_path)) as store:
        for epoch in (1, 2, 3):
            assert store.try_acquire(REPO, ISSUE, agent=agent, session=session).token == epoch
            assert store.release(REPO, ISSUE, agent=agent, session=session, token=epoch)

        assert store.try_acquire(REPO, ISSUE, agent=agent, session=session).token == 4
        live = store.read(REPO, ISSUE)
        assert live is not None and live.token == 4
        if release_last:
            assert store.release(REPO, ISSUE, agent=agent, session=session, token=4)
            assert store.read(REPO, ISSUE) is None
        assert store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent

        monkeypatch.setattr(claim_state, "_LINEAGE_MAX_ENTRIES", 2)
        audit = store.verify_claim_lineage(REPO, ISSUE, limit=1)

    assert audit.entry_count == 3
    assert audit.minted_tokens == (1, 2)
    assert audit.consistent is False
    assert audit.violations == ("claim log scan stopped at 2 entries; the verdict is incomplete",)


@pytest.mark.unit
def test_concurrent_upgrade_does_not_seed_a_second_baseline(tmp_path: Path) -> None:
    """Two processes upgrading one pre-#5278 database seed exactly one baseline per row.

    Simulates the competing process completing its upgrade between this
    process's existence check and its ``BEGIN IMMEDIATE``: when the check ran
    outside any transaction, this process then seeded a second baseline for
    the same row. The check must run inside the write transaction.
    """
    path = _pre_upgrade_database(tmp_path)
    store = claim_state.ClaimStateStore(path)
    store._execute("DROP TABLE claim_decisions")
    original_execute = store._execute
    fired = False

    def competing_upgrade(sql: str, parameters: tuple[object, ...] = ()) -> sqlite3.Cursor:
        nonlocal fired
        if "sqlite_master" in sql and not fired and not store._db.in_transaction:
            fired = True
            stale = original_execute(sql, parameters)
            rival = claim_state.ClaimStateStore(path)
            try:
                rival.try_acquire(REPO, ISSUE, agent="legacy", session="legacy-1")
            finally:
                rival.close()
            return stale
        return original_execute(sql, parameters)

    store._execute = competing_upgrade  # type: ignore[method-assign]
    try:
        store._ensure_claim_decisions()
    finally:
        del store.__dict__["_execute"]

    baselines = [entry for entry in _entries(store) if entry["event"] == "baseline"]
    assert len(baselines) == 1
    assert store.verify_claim_lineage(REPO, ISSUE).consistent is True
    store.close()


@pytest.mark.unit
def test_lineage_audit_reads_one_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A mint landing between the log scan and the live-row read is not a false violation.

    The rival mint runs when the live row is read (the old code read the log
    first, then the row, with no transaction spanning both). One read
    transaction around both reads keeps the verdict on a single snapshot.
    """
    store = _store(tmp_path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    original_scan = store._claim_log_scan
    fired = False

    def rival_mint_between_reads(key: tuple[str, str, int], *, page: int) -> tuple[list[dict[str, Any]], bool]:
        nonlocal fired
        result = original_scan(key, page=page)
        with closing(claim_state.ClaimStateStore(store._path)) as rival:
            _expire(rival)
            assert rival.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1").token == 2
        fired = True
        return result

    monkeypatch.setattr(store, "_claim_log_scan", rival_mint_between_reads)
    audit = store.verify_claim_lineage(REPO, ISSUE)
    assert audit.minted_tokens == (1,)
    assert fired is True
    assert audit.consistent is True and audit.violations == ()
    store.close()


@pytest.mark.unit
def test_deleting_the_log_does_not_re_seed_a_clean_baseline(tmp_path: Path) -> None:
    """Only the upgrade seeds a baseline; a later wipe stays visible as an unminted live epoch."""
    path = tmp_path / "claims.sqlite3"
    store = claim_state.ClaimStateStore(path)
    agent, session = CALLER
    store.try_acquire(REPO, ISSUE, agent=agent, session=session)
    store._execute("DELETE FROM claim_decisions")
    store.close()

    reopened = claim_state.ClaimStateStore(path)
    audit = reopened.verify_claim_lineage(REPO, ISSUE)
    assert audit.consistent is False
    assert any("never minted" in violation for violation in audit.violations)


@pytest.mark.unit
@pytest.mark.parametrize("holder", [CALLER, ("cursor", "cursor-1"), None], ids=["same", "other", "fresh"])
def test_claim_clock_starts_after_writer_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, holder: tuple[str, str] | None
) -> None:
    """A writer waiting across expiry cannot renew a dead token or spend its new TTL in the queue."""
    with closing(_store(tmp_path)) as blocker, closing(_store(tmp_path)) as store:
        now = 100.0

        def unblock_writer(delay: float) -> None:
            nonlocal now
            assert delay > 0 and blocker._db.in_transaction
            blocker._execute("COMMIT")
            now = 109.0

        def trace(sql: str) -> None:
            nonlocal now
            if sql == "BEGIN IMMEDIATE" and now == 109.0:
                now = 110.0  # the successful attempt reaches the exact deadline during BEGIN

        monkeypatch.setattr(claim_state, "time", SimpleNamespace(time=lambda: now, sleep=unblock_writer))
        if holder:
            first = blocker.try_acquire(REPO, ISSUE, agent=holder[0], session=holder[1], reserve_ttl_s=10)
            assert first.token == 1
        now = 105.0
        blocker._execute("BEGIN IMMEDIATE")
        store._execute("PRAGMA busy_timeout=0")  # force an actual SQLite busy retry without sleeping
        store._db.set_trace_callback(trace)
        agent, session = CALLER
        result = store.try_acquire(REPO, ISSUE, agent=agent, session=session, reserve_ttl_s=3)
        assert now == 110.0
        assert result.acquired and not result.renewed
        assert result.token == (2 if holder else 1)
        row = blocker.read(REPO, ISSUE)
        assert row is not None and row.expires_at == 113.0
        assert [e["event"] for e in _entries(store)] == (["minted", "reclaimed"] if holder else ["minted"])
        if holder:
            assert not store.release(REPO, ISSUE, agent=holder[0], session=holder[1], token=1)
            assert blocker.read(REPO, ISSUE) == row
        assert store.verify_claim_lineage(REPO, ISSUE).consistent


@pytest.mark.unit
@pytest.mark.parametrize(
    "damage",
    [
        pytest.param("DELETE FROM issue_claims", id="missing-row"),
        pytest.param("UPDATE issue_claims SET token = 1", id="rewound-row"),
        pytest.param(
            "UPDATE claim_decisions SET token = 2, predecessor_token = 2 WHERE event = 'renewed' AND token = 1",
            id="future-renewal",
        ),
        pytest.param(
            "UPDATE claim_decisions SET token = 1, predecessor_token = 1 WHERE event = 'renewed' AND token = 2",
            id="superseded-renewal",
        ),
        pytest.param(
            "UPDATE claim_decisions SET predecessor_token = 1 WHERE event = 'released'", id="stale-predecessor"
        ),
    ],
)
def test_operator_lineage_requires_the_current_epoch_at_each_decision(tmp_path: Path, damage: str) -> None:
    """A valid token from a different point in the history cannot justify a write."""
    with closing(_store(tmp_path)) as store:
        for agent, session in (CALLER, ("cursor", "cursor-1")):
            claim = store.try_acquire(REPO, ISSUE, agent=agent, session=session)
            assert store.try_acquire(REPO, ISSUE, agent=agent, session=session).renewed
            assert store.release(REPO, ISSUE, agent=agent, session=session, token=claim.token)
        assert store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent

        store._execute(damage)
        audit = store.verify_claim_lineage(REPO, ISSUE, limit=1)
        assert audit.minted_tokens == (1, 2)
        assert not audit.consistent and audit.violations


@pytest.mark.unit
@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(
            "UPDATE claim_decisions SET outcome = 'rejected' WHERE event = 'baseline'", id="rejected-baseline"
        ),
        pytest.param(
            "UPDATE claim_decisions SET predecessor_token = 1 WHERE event = 'baseline'",
            id="invalid-baseline-predecessor",
        ),
        pytest.param(
            "UPDATE claim_decisions SET predecessor_token = 0 WHERE event = 'reclaimed'",
            id="skipped-baseline-predecessor",
        ),
    ],
)
def test_operator_lineage_requires_a_single_valid_upgrade_anchor(tmp_path: Path, damage: str) -> None:
    with closing(claim_state.ClaimStateStore(_pre_upgrade_database(tmp_path))) as store:
        _expire(store)
        assert store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1").token == 4
        store._execute(damage)
        assert not store.verify_claim_lineage(REPO, ISSUE).consistent


@pytest.mark.unit
def test_operator_lineage_does_not_require_a_row_for_rejected_releases(tmp_path: Path) -> None:
    with closing(_store(tmp_path)) as store:
        assert not store.release(REPO, ISSUE, agent="cursor", session="cursor-1")
        assert store.verify_claim_lineage(REPO, ISSUE).consistent


@pytest.mark.unit
def test_operator_lineage_rejects_duplicate_baselines(tmp_path: Path) -> None:
    with closing(claim_state.ClaimStateStore(_pre_upgrade_database(tmp_path))) as store:
        store._execute(claim_state._BASELINE_INSERT, (2.0,))
        assert not store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent


def _forge_decision(store: claim_state.ClaimStateStore, event: str, outcome: str, token: int, predecessor: int) -> None:
    store._execute(
        "INSERT INTO claim_decisions (repo, kind, issue, event, outcome, agent, session, token,"
        " predecessor_token, abandoned_agent, abandoned_session, reason, at)"
        " VALUES (?, 'issue', ?, ?, ?, 'forger', 'forger-1', ?, ?, NULL, NULL, 'forged', 9.0)",
        (REPO.casefold(), ISSUE, event, outcome, token, predecessor),
    )


@pytest.mark.unit
@pytest.mark.parametrize("forced", [False, True], ids=["holder-release", "force-release"])
@pytest.mark.parametrize("again", ["renewed", "released", "force_released"])
def test_accepted_action_after_closure_on_same_token_is_detected(tmp_path: Path, forced: bool, again: str) -> None:
    """#5512: a renewal or second release after an accepted closure must not read clean."""
    with closing(_store(tmp_path)) as store:
        agent, session = CALLER
        epoch = store.try_acquire(REPO, ISSUE, agent=agent, session=session).token
        if forced:
            assert store.force_release(REPO, ISSUE, actor="hub") == epoch
        else:
            assert store.release(REPO, ISSUE, agent=agent, session=session, token=epoch)
        assert store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent

        _forge_decision(store, again, "accepted", epoch, epoch)
        audit = store.verify_claim_lineage(REPO, ISSUE, limit=1)
        assert audit.consistent is False
        assert audit.violations


@pytest.mark.unit
@pytest.mark.parametrize(
    ("logged", "row_state"),
    [("held", "unheld"), ("unheld", "held")],
    ids=["minted-but-row-unheld", "released-but-row-held"],
)
def test_final_row_state_contradicting_logged_closure_is_detected(tmp_path: Path, logged: str, row_state: str) -> None:
    """#5512: the durable row's held/unheld state must match the replayed final state."""
    with closing(_store(tmp_path)) as store:
        agent, session = CALLER
        epoch = store.try_acquire(REPO, ISSUE, agent=agent, session=session).token
        if logged == "unheld":
            assert store.release(REPO, ISSUE, agent=agent, session=session, token=epoch)
        assert store.verify_claim_lineage(REPO, ISSUE).consistent

        store._execute(
            "UPDATE issue_claims SET state = ? WHERE repo = ? AND kind = 'issue' AND issue = ?",
            (row_state, REPO.casefold(), ISSUE),
        )
        audit = store.verify_claim_lineage(REPO, ISSUE)
        assert audit.consistent is False
        assert any("state" in violation for violation in audit.violations)


@pytest.mark.unit
def test_rejected_actions_after_closure_do_not_change_the_verdict(tmp_path: Path) -> None:
    """#5512: rejected renewals/releases neither close nor reopen an epoch in the replay."""
    with closing(_store(tmp_path)) as store:
        agent, session = CALLER
        epoch = store.try_acquire(REPO, ISSUE, agent=agent, session=session).token
        assert store.release(REPO, ISSUE, agent=agent, session=session, token=epoch)
        _forge_decision(store, "renewed", "rejected", epoch, epoch)
        _forge_decision(store, "released", "rejected", epoch, epoch)
        assert store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent

        reclaimed = store.try_acquire(REPO, ISSUE, agent="cursor", session="cursor-1")
        assert reclaimed.acquired and reclaimed.token == epoch + 1
        assert store.verify_claim_lineage(REPO, ISSUE, limit=1).consistent


@pytest.mark.unit
def test_baseline_without_prior_state_still_replays_later_closures(tmp_path: Path) -> None:
    """#5512: a baseline carries no held/unheld state, but closures after it are replayed."""
    with closing(claim_state.ClaimStateStore(_pre_upgrade_database(tmp_path))) as store:
        # Baseline alone (token 3, prior state unrecorded) reads clean.
        assert store.verify_claim_lineage(REPO, ISSUE).consistent
        assert store.release(REPO, ISSUE, agent="legacy", session="legacy-1", token=3)
        assert store.verify_claim_lineage(REPO, ISSUE).consistent
        _forge_decision(store, "renewed", "accepted", 3, 3)
        assert store.verify_claim_lineage(REPO, ISSUE).consistent is False
