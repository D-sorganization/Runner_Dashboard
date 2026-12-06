"""Event-driven merge_group ejection and red-main responder (#4920).

The tests exercise the production entry points: ``classify``, ``EjectionResponder``
and the ejection HTTP routes. Ports are fakes; the ledger is real SQLite/WAL.
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from coordination.ejection_responder import (
    RECONCILE_INTERVAL_MINUTES,
    ContractError,
    EjectionResponder,
    FailureEvent,
    FailureEvidence,
    ProviderFailure,
    ResponderConfig,
    config_from_env,
    format_audit_comment,
    is_untouched_repo,
    untouched_repo_name,
)
from coordination.ejection_store import EjectionLedger
from fastapi import FastAPI
from fastapi.testclient import TestClient

_HEAD = "a" * 40
_HEAD_B = "b" * 40
_REAL = "FAILED tests/unit/test_foo.py::test_bar\nAssertionError: nope"


class Clock:
    def __init__(self, start: float = 1_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class FakeIssues:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.comments: list[tuple[str, int, str]] = []
        self._next = 100

    def open_or_update(
        self,
        *,
        repo: str,
        signature: str,
        title: str,
        body: str,
        existing: int | None,
    ) -> int:
        number = existing if existing is not None else self._next
        if existing is None:
            self._next += 1
        self.calls.append({"repo": repo, "signature": signature, "number": number, "existing": existing, "body": body})
        return number

    def post_audit_comment(self, *, repo: str, issue: int, comment: str) -> None:
        self.comments.append((repo, issue, comment))


class FakeDispatch:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    def dispatch_fix_lane(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        if self.fail:
            raise ProviderFailure("provider down")
        return f"lane-{len(self.calls)}"


class FakeReview:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []

    def enqueue_exact_head(self, *, repo: str, pr: int, head_oid: str, requester: str) -> None:
        self.calls.append((repo, pr, head_oid, requester))


class FakeLabels:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, str, str]] = []

    def apply(self, *, repo: str, issue: int, label: str, owner_record: str) -> None:
        self.calls.append((repo, issue, label, owner_record))


class FakeHolds:
    def __init__(self, record: str | None) -> None:
        self.record = record

    def owner_record(self, *, repo: str, label: str) -> str | None:
        return self.record


def _evidence(log: str = _REAL, job: str = "unit", conclusion: str = "failure") -> tuple[FailureEvidence, ...]:
    return (FailureEvidence(job, conclusion, log),)


def _event(**overrides: Any) -> FailureEvent:
    evidence = overrides.pop("evidence", None)
    base: dict[str, Any] = {
        "event_id": "evt-1",
        "repo": "Runner_Dashboard",
        "source": "merge_group",
        "action": "failed_checks",
        "head_oid": _HEAD,
        "branch": "gh-readonly-queue/main/pr-1",
        "conclusion": "failure",
        "occurred_at": "2026-12-06T01:00:00Z",
    }
    base.update(overrides)
    if evidence is None:
        evidence = _evidence()
    return FailureEvent(evidence=evidence, **base)


def _bundle(tmp_path: Path, **cfg: Any) -> dict[str, Any]:
    ledger = EjectionLedger(tmp_path / "state.sqlite3", tmp_path / "idem.sqlite3", tmp_path / "lease.sqlite3")
    issues, dispatch, review = FakeIssues(), FakeDispatch(), FakeReview()
    labels, holds = FakeLabels(), FakeHolds(cfg.pop("owner_record", None))
    clock = Clock()
    config = ResponderConfig(
        kill_switch=bool(cfg.get("kill_switch", False)),
        canary_repos=cfg.get("canary_repos", frozenset({"runner_dashboard"})),
        host=str(cfg.get("host", "nodea")),
        host_cap=int(cfg.get("host_cap", 4)),
        provider=str(cfg.get("provider", "cursor")),
        process_id=str(cfg.get("process_id", "proc-test")),
        circuit_failure_threshold=int(cfg.get("circuit_failure_threshold", 3)),
        backoff_base_s=float(cfg.get("backoff_base_s", 30.0)),
        backoff_cap_s=float(cfg.get("backoff_cap_s", 900.0)),
    )
    responder = EjectionResponder(
        ledger=ledger,
        issues=issues,
        dispatch=dispatch,
        review=review,
        labels=labels,
        holds=holds,
        config=config,
        clock=clock,
    )
    return {
        "responder": responder,
        "ledger": ledger,
        "issues": issues,
        "dispatch": dispatch,
        "review": review,
        "labels": labels,
        "holds": holds,
        "clock": clock,
    }


@pytest.mark.parametrize(
    ("log", "conclusion", "job", "expected"),
    [
        ("Resource not accessible by integration", "failure", "unit", "identity_check"),
        ("HTTP 403", "failure", "unit", "identity_check"),
        ("boom", "failure", "identity-check", "identity_check"),
        ("The job has exceeded the maximum execution time", "failure", "unit", "timeout"),
        ("", "timed_out", "unit", "timeout"),
        ("connection reset by peer", "failure", "unit", "flake"),
        ("flaky test detected", "failure", "unit", "flake"),
        ("The operation was canceled", "cancelled", "unit", "flake"),
        (_REAL, "failure", "unit", "real_test"),
    ],
)
def test_classify_failure_categories(log: str, conclusion: str, job: str, expected: str) -> None:
    from coordination.ejection_responder import classify

    event = _event(conclusion=conclusion, evidence=_evidence(log, job, conclusion))
    found = classify(event)
    assert found.category == expected
    assert found.signature
    assert found.evidence_refs == (job,)


def test_identity_marker_wins_over_timeout_language() -> None:
    from coordination.ejection_responder import classify

    log = "maximum execution time\nResource not accessible by integration"
    found = classify(_event(evidence=_evidence(log)))
    assert found.category == "identity_check"


def test_signature_is_stable_for_the_same_root_cause_and_changes_when_it_differs() -> None:
    from coordination.ejection_responder import classify

    same = classify(
        _event(evidence=_evidence("FAILED   tests/unit/test_foo.py::test_bar\nAssertionError: nope\nextra"))
    )
    original = classify(_event())
    other = classify(_event(evidence=_evidence("FAILED tests/unit/test_foo.py::test_bar\nAssertionError: different")))
    assert same.signature == original.signature
    assert other.signature != original.signature


def test_reconcile_interval_stays_inside_the_safety_window() -> None:
    assert 10 <= RECONCILE_INTERVAL_MINUTES <= 15


def test_ledger_uses_sqlite_wal(tmp_path: Path) -> None:
    ledger = EjectionLedger(tmp_path / "state.sqlite3", tmp_path / "idem.sqlite3", tmp_path / "lease.sqlite3")
    assert ledger.journal_mode() == "wal"
    assert ledger.backing_journal_modes() == {"state": "wal", "idempotency": "wal", "lease": "wal"}


def test_one_lease_and_one_process_per_action_type(tmp_path: Path) -> None:
    ledger = EjectionLedger(tmp_path / "state.sqlite3", tmp_path / "idem.sqlite3", tmp_path / "lease.sqlite3")
    assert ledger.try_lease("issue", "proc-a")
    assert ledger.try_lease("issue", "proc-a")
    assert ledger.try_lease("dispatch", "proc-b")
    assert not ledger.try_lease("issue", "proc-c")
    assert not ledger.try_lease("dispatch", "proc-a")
    ledger.release_lease("issue", "proc-a")
    assert ledger.try_lease("issue", "proc-c")


def test_invalid_event_is_rejected_before_any_write(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    with pytest.raises(ContractError):
        bundle["responder"].ingest(_event(event_id=""))
    with pytest.raises(ContractError):
        bundle["responder"].ingest(_event(head_oid="abc"))
    with pytest.raises(ContractError):
        bundle["responder"].ingest(_event(source="push"))
    assert bundle["issues"].calls == []
    assert bundle["ledger"].audit_count() == 0


def test_negative_host_cap_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ContractError):
        _bundle(tmp_path, host_cap=-1)


def test_kill_switch_pauses_every_write_until_it_is_cleared(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, kill_switch=True)
    killed = bundle["responder"].ingest(_event(repo=untouched_repo_name()))
    assert killed.decision == "killed"
    assert killed.audit is None
    assert bundle["issues"].calls == []
    assert bundle["dispatch"].calls == []
    assert bundle["ledger"].audit_count() == 0
    live = _bundle(tmp_path, kill_switch=False)
    # A fresh ledger would hide a leaked reservation. Reuse the killed ledger.
    live["responder"] = EjectionResponder(
        ledger=bundle["ledger"],
        issues=bundle["issues"],
        dispatch=bundle["dispatch"],
        review=bundle["review"],
        labels=bundle["labels"],
        holds=bundle["holds"],
        config=ResponderConfig(
            kill_switch=False,
            canary_repos=frozenset({"runner_dashboard"}),
            host="nodea",
            host_cap=4,
            provider="cursor",
            process_id="proc-test",
        ),
        clock=bundle["clock"],
    )
    decided = live["responder"].ingest(_event())
    assert decided.decision == "dispatched"


def test_canary_allowlist_and_untouched_repo_never_receive_writes(tmp_path: Path) -> None:
    name = untouched_repo_name()
    bundle = _bundle(tmp_path, canary_repos=frozenset({"runner_dashboard", name}))
    outsider = bundle["responder"].ingest(_event(event_id="evt-out", repo="Maxwell_Daemon"))
    blocked = bundle["responder"].ingest(_event(event_id="evt-blocked", repo=f"D-sorganization/{name.title()}"))
    assert outsider.decision == "not_canary"
    assert blocked.decision == "untouched_repo"
    assert bundle["issues"].calls == []
    assert bundle["dispatch"].calls == []
    assert bundle["ledger"].audit_count() == 0
    assert is_untouched_repo(name)
    assert is_untouched_repo(name.title())


def test_config_from_env_parses_kill_switch_and_canary() -> None:
    cfg = config_from_env(
        {"RD_RESPONDER_KILL": "on", "RESPONDER_CANARY_REPOS": f"Runner_Dashboard, {untouched_repo_name()} "},
        process_id="p",
        host="nodea",
        host_cap=2,
        provider="cursor",
    )
    assert cfg.kill_switch is True
    quiet = config_from_env({}, process_id="p", host="nodea", host_cap=2, provider="cursor")
    assert quiet.kill_switch is False
    assert quiet.canary_repos == frozenset()
    assert cfg.canary_repos == frozenset({"runner_dashboard", untouched_repo_name()})


def test_non_main_check_is_ignored_and_does_not_evict_the_head(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    event = _event(source="check_suite", action="completed", branch="feature", conclusion="failure")
    decided = bundle["responder"].ingest(event)
    assert decided.decision == "ignored"
    assert bundle["issues"].calls == []
    assert not bundle["ledger"].is_evicted_head(event.repo, event.head_oid)


def test_ingest_dedupes_one_issue_and_one_lane_per_signature(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    first = bundle["responder"].ingest(_event())
    second = bundle["responder"].ingest(_event(event_id="evt-2"))
    replay = bundle["responder"].ingest(_event())
    assert first.decision == "dispatched"
    assert first.issue_number == second.issue_number
    assert first.lane_id == "lane-1"
    assert second.decision == "already_dispatched"
    assert second.lane_id == first.lane_id
    assert replay.decision == "replay"
    assert replay.issue_number == first.issue_number
    assert len(bundle["dispatch"].calls) == 1
    assert len(bundle["issues"].calls) == 2
    assert bundle["issues"].calls[1]["existing"] == first.issue_number
    assert bundle["ledger"].is_evicted_head("Runner_Dashboard", _HEAD)
    assert bundle["labels"].calls == []
    comment = bundle["issues"].comments[-1][2]
    assert "<!-- ejection-audit v1 -->" in comment
    assert "real_test" in comment
    assert _HEAD in comment
    assert "evt-2" in comment
    parsed = format_audit_comment(first.audit)
    assert parsed.startswith("<!-- ejection-audit v1 -->")
    assert bundle["ledger"].audit_count() >= 2


def test_same_event_with_a_different_payload_is_a_mismatch(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    bundle["responder"].ingest(_event())
    mismatch = bundle["responder"].ingest(_event(head_oid=_HEAD_B))
    assert mismatch.decision == "mismatch"
    assert len(bundle["dispatch"].calls) == 1


def test_a_busy_dispatch_lease_does_not_dispatch_and_can_be_retried(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    assert bundle["ledger"].try_lease("dispatch", "other-proc")
    busy = bundle["responder"].ingest(_event())
    assert busy.decision == "lease_busy"
    assert bundle["dispatch"].calls == []
    bundle["ledger"].release_lease("dispatch", "other-proc")
    retried = bundle["responder"].ingest(_event())
    assert retried.decision == "dispatched"
    assert len(bundle["dispatch"].calls) == 1


def test_a_busy_issue_lease_writes_nothing(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    assert bundle["ledger"].try_lease("issue", "other-proc")
    busy = bundle["responder"].ingest(_event())
    assert busy.decision == "lease_busy"
    assert bundle["issues"].calls == []
    assert bundle["dispatch"].calls == []


def test_host_cap_allows_only_one_lane_on_a_full_host(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, host_cap=1)
    first = bundle["responder"].ingest(_event())
    other = _event(event_id="evt-2", evidence=_evidence("FAILED tests/unit/test_bar.py::test_other\nAssertionError: x"))
    capped = bundle["responder"].ingest(other)
    assert first.decision == "dispatched"
    assert capped.decision == "host_capped"
    assert len(bundle["dispatch"].calls) == 1
    assert bundle["dispatch"].calls[0]["host"] == "nodea"
    assert bundle["dispatch"].calls[0]["provider"] == "cursor"


def test_provider_backoff_is_exponential_and_shared_across_repos(tmp_path: Path) -> None:
    bundle = _bundle(
        tmp_path,
        canary_repos=frozenset({"runner_dashboard", "repository_management"}),
        backoff_base_s=10.0,
        backoff_cap_s=1000.0,
        circuit_failure_threshold=5,
    )
    bundle["dispatch"].fail = True
    failed = bundle["responder"].ingest(_event())
    assert failed.decision == "provider_failed"
    backed = bundle["responder"].ingest(_event())
    assert backed.decision == "backoff"
    assert len(bundle["dispatch"].calls) == 1
    bundle["clock"].now += 10
    bundle["dispatch"].fail = False
    recovered = bundle["responder"].ingest(_event(repo="Repository_Management"))
    assert recovered.decision == "dispatched"
    assert len(bundle["dispatch"].calls) == 2


def test_circuit_breaker_is_fleet_scoped_until_a_success(tmp_path: Path) -> None:
    bundle = _bundle(
        tmp_path,
        canary_repos=frozenset({"runner_dashboard", "repository_management"}),
        circuit_failure_threshold=3,
        backoff_base_s=10.0,
    )
    for _ in range(3):
        bundle["responder"].report_provider_outcome(success=False)
    bundle["clock"].now += 10_000
    opened = bundle["responder"].ingest(_event(repo="Repository_Management"))
    assert opened.decision == "circuit_open"
    assert bundle["dispatch"].calls == []
    bundle["responder"].report_provider_outcome(success=True)
    closed = bundle["responder"].ingest(_event())
    assert closed.decision == "dispatched"


def test_same_head_is_never_requeued_and_a_new_green_head_is_routed_once(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    bundle["responder"].ingest(_event())
    refused = bundle["responder"].route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD, checks_green=True, author="someone-else"
    )
    assert refused.decision == "same_head_refused"
    assert bundle["review"].calls == []
    dark = bundle["responder"].route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=False, author="someone-else"
    )
    assert dark.decision == "not_green"
    self_review = bundle["responder"].route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=True, author="ejection-responder"
    )
    assert self_review.decision == "self_review_refused"
    routed = bundle["responder"].route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=True, author="someone-else"
    )
    again = bundle["responder"].route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=True, author="someone-else"
    )
    assert routed.decision == "review_routed"
    assert again.decision == "replay"
    assert bundle["review"].calls == [("Runner_Dashboard", 12, _HEAD_B, "ejection-responder")]


def test_hold_labels_require_a_matching_owner_record(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, owner_record="owner-44")
    missing = bundle["responder"].touch_hold_label(
        repo="Runner_Dashboard", issue=9, label="do-not-merge", owner_record=None
    )
    mismatch = bundle["responder"].touch_hold_label(
        repo="Runner_Dashboard", issue=9, label="hold", owner_record="other"
    )
    applied = bundle["responder"].touch_hold_label(
        repo="Runner_Dashboard", issue=9, label="hold", owner_record="owner-44"
    )
    assert missing.decision == "hold_refused"
    assert mismatch.decision == "hold_refused"
    assert applied.decision == "hold_applied"
    assert bundle["labels"].calls == [("Runner_Dashboard", 9, "hold", "owner-44")]
    bundle["responder"].ingest(_event())
    assert bundle["labels"].calls == [("Runner_Dashboard", 9, "hold", "owner-44")]


def test_reconcile_is_deterministic_and_quiet_inside_the_window(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    now = datetime(2026, 12, 6, tzinfo=UTC)
    assert bundle["responder"].reconcile_due(now)
    later_id = _event(
        event_id="evt-b",
        head_oid=_HEAD_B,
        evidence=_evidence("FAILED tests/unit/test_bar.py::test_other\nAssertionError: x"),
    )
    earlier_id = _event(event_id="evt-a")
    results = bundle["responder"].reconcile([later_id, earlier_id], now)
    assert [item.audit.event_id for item in results if item.audit is not None] == ["evt-a", "evt-b"]
    assert not bundle["responder"].reconcile_due(now + timedelta(minutes=5))
    assert bundle["responder"].reconcile([earlier_id], now + timedelta(minutes=5)) == []
    assert len(bundle["dispatch"].calls) == 2
    assert bundle["responder"].reconcile_due(now + timedelta(minutes=RECONCILE_INTERVAL_MINUTES))
    replayed = bundle["responder"].reconcile([earlier_id], now + timedelta(minutes=RECONCILE_INTERVAL_MINUTES))
    assert replayed[0].decision == "replay"
    assert len(bundle["dispatch"].calls) == 2


def test_kill_switch_skips_the_reconcile_stamp(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path, kill_switch=True)
    now = datetime(2026, 12, 6, tzinfo=UTC)
    assert bundle["responder"].reconcile([_event()], now) == []
    assert bundle["responder"].reconcile_due(now)
    assert bundle["ledger"].audit_count() == 0


def test_naive_reconcile_clock_is_rejected(tmp_path: Path) -> None:
    bundle = _bundle(tmp_path)
    with pytest.raises(ContractError):
        bundle["responder"].reconcile([], datetime(2026, 12, 6))


def test_events_route_ingests_and_lists_one_dispatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RESPONDER_CANARY_REPOS", "Runner_Dashboard")
    monkeypatch.setenv("RD_RESPONDER_KILL", "0")
    from routers import ejection

    app = FastAPI()
    app.include_router(ejection.router)
    app.dependency_overrides[ejection.require_ejection_writer] = lambda: "writer"
    app.dependency_overrides[ejection.require_ejection_reader] = lambda: "reader"
    client = TestClient(app)
    body = {
        "event_id": "evt-http-1",
        "repo": "Runner_Dashboard",
        "source": "workflow_run",
        "action": "completed",
        "head_oid": _HEAD,
        "branch": "main",
        "conclusion": "failure",
        "occurred_at": "2026-12-06T01:00:00Z",
        "evidence": [{"job_name": "unit", "conclusion": "failure", "log_excerpt": _REAL}],
    }
    created = client.post("/api/coordination/ejection/events", json=body)
    assert created.status_code == 200
    payload = created.json()
    assert payload["decision"] == "dispatched"
    assert payload["lane_id"]
    listed = client.get("/api/coordination/ejection/dispatches")
    assert listed.status_code == 200
    assert listed.json()["dispatches"][0]["lane_id"] == payload["lane_id"]
    replay = client.post("/api/coordination/ejection/events", json=body)
    assert replay.json()["decision"] == "replay"
    again = client.get("/api/coordination/ejection/dispatches")
    assert len(listed.json()["dispatches"]) == 1
    assert len(again.json()["dispatches"]) == 1


def test_gh_issue_port_creates_once_and_comments_on_update() -> None:
    from coordination.ejection_ports import GhCommandIssuePort

    calls: list[list[str]] = []

    def run(argv: list[str]) -> str:
        calls.append(argv)
        if argv[0] == "issue" and argv[1] == "list":
            return "[]"
        return "https://github.com/D-sorganization/Runner_Dashboard/issues/55\n"

    port = GhCommandIssuePort(run)
    number = port.open_or_update(
        repo="Runner_Dashboard",
        signature="real_test:unit:abc",
        title="[real_test] unit",
        body="ejection-signature: real_test:unit:abc",
        existing=None,
    )
    assert number == 55
    again = port.open_or_update(
        repo="Runner_Dashboard",
        signature="real_test:unit:abc",
        title="[real_test] unit",
        body="update",
        existing=55,
    )
    assert again == 55
    assert any(cmd[1] == "create" for cmd in calls)
    assert any(cmd[1] == "comment" for cmd in calls)
    assert sum(1 for cmd in calls if len(cmd) > 1 and cmd[1] == "create") == 1


def test_gh_hold_port_refuses_without_an_owner_record() -> None:
    from coordination.ejection_ports import GhHoldLabelPort

    calls: list[list[str]] = []
    port = GhHoldLabelPort(calls.append)
    with pytest.raises(ContractError):
        port.apply(repo="Runner_Dashboard", issue=9, label="hold", owner_record="  ")
    assert calls == []
    port.apply(repo="Runner_Dashboard", issue=9, label="hold", owner_record="owner-44")
    assert calls and "hold" in calls[0]


def test_production_builder_records_one_independent_review(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DASHBOARD_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("RESPONDER_CANARY_REPOS", "Runner_Dashboard")
    monkeypatch.delenv("RD_RESPONDER_KILL", raising=False)
    from coordination.ejection_ports import build_responder

    responder = build_responder()
    routed = responder.route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=True, author="someone-else"
    )
    again = responder.route_green_head(
        repo="Runner_Dashboard", pr=12, head_oid=_HEAD_B, checks_green=True, author="someone-else"
    )
    assert routed.decision == "review_routed"
    assert again.decision == "replay"
    assert responder.reviews() == [
        {
            "repo": "Runner_Dashboard",
            "pr": 12,
            "head_oid": _HEAD_B,
            "requester": "ejection-responder",
            "created_at": responder.reviews()[0]["created_at"],
        }
    ]
    assert len(responder.reviews()) == 1


def test_state_journal_mode_is_wal_on_the_file(tmp_path: Path) -> None:
    path = tmp_path / "state.sqlite3"
    EjectionLedger(path, tmp_path / "idem.sqlite3", tmp_path / "lease.sqlite3")
    conn = sqlite3.connect(path)
    try:
        mode = conn.execute("PRAGMA journal_mode").fetchone()
    finally:
        conn.close()
    assert mode is not None
    assert str(mode[0]).lower() == "wal"
