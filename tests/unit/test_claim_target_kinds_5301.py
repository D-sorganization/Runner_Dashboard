"""Issue claims and PR claims occupy separate lease key spaces (#5301).

PR #5309 minted the token; the issue body also requires the typed lease path:
``repo#number`` alone must not decide ownership, so the two kinds fence independently.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from functools import partial
from pathlib import Path
from typing import Any

import pytest
from coordination import claim_state as claim_state_mod
from coordination import claims as claims_mod

from tests.api.coordination_fake_rm import FakeRM, claim_status, install, lease_result, release_result

REPO = "Tools"
ISSUE = 5301
AGENT = "codex"
SESSION = f"{AGENT}-lane"


@pytest.fixture
def rm(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRM]:
    generator = install(tmp_path, monkeypatch, {}, repos=REPO)
    fake = next(generator)
    claim_state_mod.reset_claim_state_store()
    monkeypatch.setattr(claims_mod, "evidence_fetch", lambda _path: [])
    monkeypatch.setattr(claims_mod, "classify_release_reason", lambda *_a, **_k: "completed")
    monkeypatch.setattr(claims_mod, "record_job_claim_activity", lambda **_k: None)
    fake.respond("check_agent_claim", claim_status(False))
    fake.respond("post_agent_lease", lease_result())
    fake.respond("release_agent_lease", release_result())
    try:
        yield fake
    finally:
        claim_state_mod.reset_claim_state_store()
        next(generator, None)


def _claim(kind: str) -> int:
    result = claims_mod.claim(REPO, ISSUE, agent=AGENT, session=SESSION, intent="test", kind=kind)
    assert result["kind"] == kind
    return int(result["lease_token"])


def _release(kind: str, token: int | None) -> dict[str, object]:
    return claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", lease_token=token, kind=kind)


def _row(kind: str):
    return claim_state_mod.get_store().read(REPO, ISSUE, kind=kind)


def _expire(kind: str) -> None:
    claim_state_mod.get_store()._execute("UPDATE issue_claims SET expires_at = 1 WHERE kind = ?", (kind,))


def _release_calls(rm: FakeRM) -> int:
    return sum(name == "release_agent_lease" for name, _argv in rm.calls())


@pytest.mark.unit
def test_issue_and_pr_claims_do_not_share_a_lease_key_space(rm: FakeRM) -> None:
    """Both kinds on one repo#number are independent holdings with independent renewals."""
    issue_token = _claim("issue")
    pr_token = _claim("pr")
    assert _row("issue").token == issue_token
    assert _row("pr").token == pr_token
    assert _claim("pr") == pr_token  # renewal stays inside its key space
    assert _row("issue").token == issue_token
    assert _release("issue", issue_token)["released"] is True
    assert _row("issue") is None
    assert _row("pr").token == pr_token


@pytest.mark.unit
def test_release_token_is_fenced_to_its_kind(rm: FakeRM) -> None:
    """Key-space epochs advance apart; a newer issue token cannot retire the PR lease."""
    _claim("issue")
    pr_token = _claim("pr")
    _expire("issue")
    newer_issue_token = _claim("issue")
    assert newer_issue_token != pr_token
    with pytest.raises(claims_mod.StaleLeaseTokenError):
        _release("pr", newer_issue_token)
    assert _release_calls(rm) == 0
    assert _release("pr", pr_token)["released"] is True
    assert _release_calls(rm) == 1
    assert _row("issue").token == newer_issue_token


@pytest.mark.unit
def test_release_without_token_is_refused_and_a_force_close_stays_kind_local(rm: FakeRM) -> None:
    """#5278 retired the token-less fallback; only the hub force close remains, still key-space-local."""
    first = _claim("issue")
    assert _claim("pr") == 1
    _release("issue", first)
    assert _claim("issue") == first + 1
    assert _row("pr").token == 1
    with pytest.raises(claims_mod.MissingLeaseTokenError):
        _release("pr", None)
    assert _row("pr").token == 1  # the refusal wrote nothing
    forced = claims_mod.release(
        REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", kind="pr", force=True
    )  # fmt: skip
    assert forced["released"] is True
    assert _row("pr") is None
    assert _row("issue") is not None


@pytest.mark.unit
@pytest.mark.parametrize("kind", ["pull", "", "issue-pr", None, True, 1, float("nan"), float("inf"), "ISSIES"])
def test_invalid_kind_is_refused_before_any_write(rm: FakeRM, kind: object) -> None:
    with pytest.raises(ValueError):
        claims_mod.claim(REPO, ISSUE, agent=AGENT, session=SESSION, intent="test", kind=kind)
    with pytest.raises(ValueError):
        claims_mod.release(REPO, ISSUE, agent=AGENT, session=SESSION, reason="done", kind=kind)
    assert rm.calls() == []


@pytest.mark.unit
@pytest.mark.parametrize("issue", [True, 2**63])
@pytest.mark.parametrize(
    "operation",
    [
        claims_mod.cached_board_claim,
        partial(claims_mod.classify_release_reason, agent_reason="done"),
        claims_mod.read_local,
        claims_mod.check,
        partial(claims_mod.claim, agent=AGENT, session=SESSION, intent="test", kind="pr"),
        partial(claims_mod.post_lease, agent=AGENT, session=SESSION, intent="heartbeat"),
        partial(claims_mod.release, agent=AGENT, session=SESSION, reason="done", force=True),
    ],
    ids=["board", "release-evidence", "local", "live", "claim", "post", "force-release"],
)
def test_invalid_issue_refused_before_claim_io(
    monkeypatch: pytest.MonkeyPatch, operation: Callable[[str, int], object], issue: int
) -> None:
    """Direct Python callers must meet the same issue contract as HTTP clients."""
    from coordination import claims_read

    def unexpected_io(*args: object, **kwargs: object) -> None:
        pytest.fail("invalid key reached claim I/O")

    monkeypatch.setattr(claims_mod.board_mod, "cached_board_state", unexpected_io)
    monkeypatch.setattr(claims_mod, "evidence_fetch", unexpected_io)
    monkeypatch.setattr(claims_read, "read", unexpected_io)
    monkeypatch.setattr(claims_mod, "run_module", unexpected_io)
    monkeypatch.setattr(claims_mod, "classify_release_reason", unexpected_io)
    with pytest.raises(ValueError, match="issue"):
        operation(REPO, issue)


@pytest.mark.unit
@pytest.mark.parametrize("alias", [True, 1.0])
def test_board_presence_cannot_alias_an_integer_issue(
    rm: FakeRM, monkeypatch: pytest.MonkeyPatch, alias: object
) -> None:
    """A malformed session cannot reserve issue 1 or hide its actual holder."""
    session = {"repo": REPO, "issue": alias, "agent": "other", "branch": "other/work"}
    sessions = [session]
    monkeypatch.setattr(claims_mod.board_mod, "cached_board_state", lambda: {"available": True, "sessions": sessions})
    assert claims_mod.check(REPO, 1)["held"] is False
    sessions.append({**session, "issue": 1, "agent": AGENT})
    holder = claims_mod.cached_board_claim(REPO, 1)
    assert holder is not None and holder["agent"] == AGENT


@pytest.mark.unit
def test_legacy_database_rows_become_issue_claims(tmp_path: Path) -> None:
    """Pre-#5301 rows (PK repo,issue, no kind column) migrate to the issue key space only."""
    kinds = (claim_state_mod.normalize_kind("PR"), claim_state_mod.normalize_kind(" issue "))
    assert kinds == ("pr", "issue")  # the wire accepts case-folded spellings
    path = _legacy_database(tmp_path, with_token=True)
    store = claim_state_mod.ClaimStateStore(path)
    assert store.read(REPO, ISSUE).token == 4
    assert store.read(REPO, ISSUE, kind="pr") is None
    assert store.try_acquire(REPO, ISSUE, agent=AGENT, session=SESSION).renewed
    fresh = store.try_acquire(REPO, ISSUE, agent="gemini", session="gemini-1", kind="pr")
    assert fresh.acquired and fresh.token == 1
    assert store.read(REPO, ISSUE, kind="issue").token == 4
    store.close()
    reopened = claim_state_mod.ClaimStateStore(path)  # reopening never re-runs the migration
    assert reopened.read(REPO, ISSUE, kind="pr").token == 1
    assert reopened.read(REPO, ISSUE, kind="issue").agent == AGENT
    reopened.close()


def _legacy_database(tmp_path: Path, *, with_token: bool) -> Path:
    path = tmp_path / "claims.sqlite3"
    columns = ", expires_at REAL, token INTEGER NOT NULL DEFAULT 1" if with_token else ""
    values = ", 9999999999, 4" if with_token else ""
    with closing(sqlite3.connect(path, isolation_level=None)) as db:
        db.execute(
            "CREATE TABLE issue_claims (repo TEXT NOT NULL, issue INTEGER NOT NULL, agent TEXT NOT NULL,"
            f" session TEXT NOT NULL, state TEXT NOT NULL, updated_at REAL NOT NULL{columns},"
            " PRIMARY KEY (repo, issue))"
        )
        db.execute(
            f"INSERT INTO issue_claims VALUES (?, ?, ?, ?, 'held', 1{values})",
            (REPO.casefold(), ISSUE, AGENT, SESSION),
        )
    return path


@pytest.mark.unit
@pytest.mark.parametrize(("with_token", "pr_number"), [(True, ISSUE + 1), (True, ISSUE), (False, ISSUE)])
def test_competing_legacy_upgrade_preserves_pr_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_token: bool, pr_number: int
) -> None:
    """Let a rival finish upgrading and claim a PR just before our first migration write."""
    path = _legacy_database(tmp_path, with_token=with_token)
    raced = False

    class DelayedConnection(sqlite3.Connection):
        def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
            nonlocal raced
            if not raced and sql.startswith(("BEGIN IMMEDIATE", "ALTER TABLE issue_claims")):
                raced = True
                with closing(claim_state_mod.ClaimStateStore(path)) as rival:
                    grant = rival.try_acquire(REPO, pr_number, kind="pr", agent="cursor", session="cursor-1")
                    assert grant.acquired and grant.token == 1
            return super().execute(sql, parameters)

    monkeypatch.setattr(sqlite3, "connect", partial(sqlite3.connect, factory=DelayedConnection))
    with closing(claim_state_mod.ClaimStateStore(path)) as store:
        assert raced
        pr = store.read(REPO, pr_number, kind="pr")
        assert pr is not None and (pr.session, pr.token) == ("cursor-1", 1)
        issue = store.read(REPO, ISSUE)
        assert issue is not None and (issue.session, issue.token) == (SESSION, 4 if with_token else 1)
        if pr_number != ISSUE:
            assert store.read(REPO, pr_number) is None
        assert not store.try_acquire(REPO, pr_number, kind="pr", agent=AGENT, session=SESSION).acquired
        assert [entry["event"] for entry in store.claim_log(REPO, ISSUE)] == ["baseline"]
        assert store.verify_claim_lineage(REPO, ISSUE).consistent
        assert store.verify_claim_lineage(REPO, pr_number, kind="pr").consistent
