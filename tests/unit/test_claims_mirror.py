"""Claims read model mirror: parse, apply (replay/reorder), reconcile and alerts (#4596).

The hub-side mirror of GitHub claim state must be idempotent, replay-safe and
reorder-tolerant; the periodic reconcile owns a defined cursor, a recovery path
that never advances it on failure, and lag/failure alerts beyond stated bounds.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from coordination.claims_mirror import (
    SOURCE_RECONCILE,
    SOURCE_WEBHOOK,
    ClaimEvent,
    ClaimsMirrorStore,
    parse_claim_event,
    reconcile_once,
)


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def _event(**over: Any) -> ClaimEvent:
    base: dict[str, Any] = {
        "repo": "Tools",
        "issue": 12,
        "agent": "codex",
        "session": "codex-12",
        "held": True,
        "as_of": 1000.0,
    }
    base.update(over)
    return ClaimEvent(**base)


@pytest.fixture
def store(tmp_path: Path) -> ClaimsMirrorStore:
    st = ClaimsMirrorStore(tmp_path / "claims_mirror.sqlite3")
    yield st
    st.close()


# ── webhook payload parsing ──────────────────────────────────────────────────


def _issues_payload(action: str, label: str, *, updated: str = "2026-11-29T10:00:00Z") -> dict[str, Any]:
    return {
        "action": action,
        "label": {"name": label},
        "issue": {"number": 12, "updated_at": updated, "state": "open"},
        "repository": {"name": "Tools", "owner": {"login": "D-sorganization"}},
    }


def test_claim_label_events_parse_to_held_and_unreleased() -> None:
    (held,) = parse_claim_event("issues", _issues_payload("labeled", "claim:codex"), org="D-sorganization")
    assert (held.repo, held.issue, held.agent, held.held) == ("Tools", 12, "codex", True)
    assert held.as_of == _epoch("2026-11-29T10:00:00Z")
    (gone,) = parse_claim_event("issues", _issues_payload("unlabeled", "claim:codex"), org="D-sorganization")
    assert gone.held is False


def test_non_claim_label_and_foreign_org_parse_to_nothing() -> None:
    assert parse_claim_event("issues", _issues_payload("labeled", "type:task"), org="D-sorganization") == []
    payload = _issues_payload("labeled", "claim:codex")
    payload["repository"]["owner"]["login"] = "someone-else"
    assert parse_claim_event("issues", payload, org="D-sorganization") == []


_LEASE_BODY = (
    "<!-- agent-lease v1 -->\n"
    "```yaml\n"
    "agent: codex\n"
    "session: codex-12\n"
    "claimed_at: 2026-11-29T10:00:00+00:00\n"
    "expires_at: 2026-11-29T12:00:00+00:00\n"
    "intent: implement\n"
    "```"
)


def _comment_body(body: str) -> dict[str, Any]:
    return {
        "action": "created",
        "comment": {"body": body, "created_at": "2026-11-29T10:00:05Z"},
        "issue": {"number": 12},
        "repository": {"name": "Tools", "owner": {"login": "D-sorganization"}},
    }


def test_lease_comment_parses_when_header_is_first_line() -> None:
    (ev,) = parse_claim_event("issue_comment", _comment_body(_LEASE_BODY), org="D-sorganization")
    assert (ev.agent, ev.session, ev.held) == ("codex", "codex-12", True)
    # A quoted block lower in the comment can never forge a claim (#1708).
    assert parse_claim_event("issue_comment", _comment_body("done\n" + _LEASE_BODY), org="D-sorganization") == []


def test_release_comments_end_the_claim() -> None:
    v2 = '<!-- agent-lease v2 release -->\n```json\n{"agent": "codex", "session": "codex-12", "reason": "done"}\n```'
    (ev,) = parse_claim_event("issue_comment", _comment_body(v2), org="D-sorganization")
    assert (ev.agent, ev.held) == ("codex", False)
    legacy = "<!-- agent-lease v1 release --> Agent `codex` releasing lease: work completed"
    (old,) = parse_claim_event("issue_comment", _comment_body(legacy), org="D-sorganization")
    assert (old.agent, old.held) == ("codex", False)


def test_pull_request_events_target_closed_issues_by_author() -> None:
    def pr(action: str) -> dict[str, Any]:
        return {
            "action": action,
            "pull_request": {
                "number": 44,
                "title": "fix: close two issues",
                "body": "Closes #12\nFixes #13",
                "updated_at": "2026-11-29T11:00:00Z",
                "user": {"login": "codex-bot"},
            },
            "repository": {"name": "Tools", "owner": {"login": "D-sorganization"}},
        }

    opened = parse_claim_event("pull_request", pr("opened"), org="D-sorganization")
    assert {(e.issue, e.agent, e.held) for e in opened} == {(12, "codex-bot", True), (13, "codex-bot", True)}
    closed = parse_claim_event("pull_request", pr("closed"), org="D-sorganization")
    assert all(not e.held for e in closed)
    assert parse_claim_event("pull_request", pr("synchronize"), org="D-sorganization") == []


# ── store semantics: idempotent, replay-safe, reorder-tolerant ───────────────


@pytest.mark.parametrize("invalid", [True, 12.5, "12", 2**63])
def test_mirror_rejects_invalid_keys_before_coercion(store: ClaimsMirrorStore, invalid: Any) -> None:
    store.apply(_event(), SOURCE_WEBHOOK)
    with pytest.raises(ValueError, match="issue"):
        store.get("Tools", invalid)
    with pytest.raises(ValueError, match="issue"):
        _event(issue=invalid)
    for name, payload in [
        ("issues", _issues_payload("labeled", "claim:codex")),
        ("issue_comment", _comment_body(_LEASE_BODY)),
    ]:
        payload["issue"]["number"] = invalid
        assert parse_claim_event(name, payload, org="D-sorganization") == []


def test_apply_is_idempotent_and_exposes_source_version_as_of(store: ClaimsMirrorStore) -> None:
    assert store.apply(_event(), SOURCE_WEBHOOK, now=1500.0) == "applied"
    assert store.apply(_event(), SOURCE_WEBHOOK, now=1600.0) == "unchanged"
    row = store.get("Tools", 12)
    assert row is not None
    assert row["source"] == "webhook" and row["version"] == 1 and row["as_of"] == 1000.0
    assert row["updated_at"] == 1500.0 and row["held"] is True


def test_stale_event_never_overwrites_newer_state(store: ClaimsMirrorStore) -> None:
    store.apply(_event(held=True, as_of=1000.0), SOURCE_WEBHOOK, now=1500.0)
    assert store.apply(_event(held=False, as_of=500.0), SOURCE_WEBHOOK, now=1600.0) == "stale"
    row = store.get("tools", 12)
    assert row is not None and row["held"] is True and row["version"] == 1


def test_newer_event_replaces_holder_and_bumps_version(store: ClaimsMirrorStore) -> None:
    store.apply(_event(agent="codex", as_of=1000.0), SOURCE_WEBHOOK, now=1500.0)
    assert store.apply(_event(agent="claude", session="claude-12", as_of=2000.0), SOURCE_WEBHOOK, now=2500.0) == (
        "applied"
    )
    row = store.get("Tools", 12)
    assert row is not None and (row["agent"], row["session"], row["version"]) == ("claude", "claude-12", 2)


def test_label_event_keeps_session_from_richer_lease(store: ClaimsMirrorStore) -> None:
    store.apply(_event(agent="codex", session="codex-12", as_of=1000.0), SOURCE_WEBHOOK, now=1500.0)
    store.apply(_event(agent="codex", session="", as_of=2000.0), SOURCE_RECONCILE, now=2500.0)
    row = store.get("Tools", 12)
    assert row is not None and row["session"] == "codex-12" and row["source"] == "reconcile"


# ── reconcile: defined cursor, recovery, alerts ──────────────────────────────


def _issue(number: int, updated: str, labels: list[str], state: str = "open") -> dict[str, Any]:
    return {"number": number, "updated_at": updated, "labels": [{"name": n} for n in labels], "state": state}


class FakeFetch:
    def __init__(self, pages: list[Any]) -> None:
        self.pages = list(pages)
        self.paths: list[str] = []

    def __call__(self, path: str) -> Any:
        self.paths.append(path)
        page = self.pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


@pytest.mark.parametrize("invalid", [12.5, 0, False, "", None, 2**63, pytest.param(..., id="missing")])
def test_reconcile_invalid_key_preserves_claim_and_retry_window(store: ClaimsMirrorStore, invalid: object) -> None:
    previous = _issue(12, "2026-11-29T09:00:00Z", ["claim:codex"])
    reconcile_once(store, FakeFetch([[previous]]), repos=["Tools"])
    before = store.cursor()
    item = _issue(12, "2026-11-29T10:00:00Z", [])
    if invalid is ...:
        del item["number"]
    else:
        item["number"] = invalid
    later = _issue(13, "2026-11-29T11:00:00Z", [])
    fetch = FakeFetch([[item, later], [{**item, "number": 12}, later]])
    with pytest.raises(ValueError, match="issue"):
        reconcile_once(store, fetch, repos=["Tools"])
    assert store.cursor() == before
    row = store.get("Tools", 12)
    assert row is not None and row["held"] and row["version"] == 1

    reconcile_once(store, fetch, repos=["Tools"])
    assert fetch.paths[0] == fetch.paths[1]
    assert store.cursor() == _epoch(later["updated_at"])
    row = store.get("Tools", 12)
    assert row is not None and not row["held"] and row["version"] == 2


def test_reconcile_advances_cursor_after_success(store: ClaimsMirrorStore) -> None:
    fetch = FakeFetch([[_issue(12, "2026-11-29T10:00:00Z", ["claim:codex"]), _issue(9, "2026-11-29T09:00:00Z", [])]])
    report = reconcile_once(store, fetch, now=2000.0, repos=["Tools"], org="D-sorganization")
    assert report["applied"] == 2 and report["cursor"] == _epoch("2026-11-29T10:00:00Z")
    assert "since=" in fetch.paths[0]
    row = store.get("Tools", 12)
    assert row is not None and row["source"] == "reconcile" and row["held"] is True
    # A closed issue's claim label must not read as held.
    fetch2 = FakeFetch([[_issue(12, "2026-11-29T12:00:00Z", ["claim:codex"], state="closed")]])
    reconcile_once(store, fetch2, now=3000.0, repos=["Tools"], org="D-sorganization")
    row = store.get("Tools", 12)
    assert row is not None and row["held"] is False


def test_reconcile_failure_keeps_cursor_and_counts_failures(store: ClaimsMirrorStore) -> None:
    ok = FakeFetch([[_issue(12, "2026-11-29T10:00:00Z", ["claim:codex"])]])
    reconcile_once(store, ok, now=2000.0, repos=["Tools"], org="D-sorganization")
    before = store.cursor()
    for i in range(3):
        with pytest.raises(RuntimeError):
            reconcile_once(store, FakeFetch([RuntimeError("gh api failed")]), now=2500.0 + i, repos=["Tools"])
    assert store.cursor() == before
    status = store.status(now=2500.0, failure_budget=3)
    assert status["consecutive_failures"] == 3 and "reconcile_failing" in status["alerts"]
    # Recovery: the next success resumes from the retained cursor and clears the alert.
    fetch = FakeFetch([[]])
    reconcile_once(store, fetch, now=2800.0, repos=["Tools"], org="D-sorganization")
    assert store.status(now=2800.0)["consecutive_failures"] == 0
    assert fetch.paths[0].startswith("/repos/D-sorganization/Tools/issues?")


def test_status_alerts_when_ingest_lag_exceeds_bound(store: ClaimsMirrorStore) -> None:
    store.note_delivery(1000.0)
    assert store.status(now=1000.0 + 899)["ok"] is True
    late = store.status(now=1000.0 + 901)
    assert late["ok"] is False and "webhook_lag" in late["alerts"]
    assert late["webhook_lag_s"] == pytest.approx(901.0)
