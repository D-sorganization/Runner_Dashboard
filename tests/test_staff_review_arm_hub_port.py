"""RDHubPort: required checks, prompt, context and an end-to-end dry run (Refs #4249)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest
from staff.review_arm.armer import GitHubArmer
from staff.review_arm.hub_port import CHECKS_QUERY, RDHubPort, required_checks_green, review_prompt
from staff.review_arm.ledger import Ledger, Verdict
from staff.review_arm.policy import Candidate, Decision
from staff.review_arm.processor import VerdictProcessor
from staff.review_arm.service import ReviewArmService
from staff.review_arm.settings import Settings

HEAD = "a" * 40
APPROVED = "c" * 40


def _checks(nodes: list[dict[str, Any]], *, truncated: bool = False, oid: str = HEAD) -> dict[str, Any]:
    rollup = {"contexts": {"pageInfo": {"hasNextPage": truncated}, "nodes": nodes}}
    return {
        "repository": {"pullRequest": {"commits": {"nodes": [{"commit": {"oid": oid, "statusCheckRollup": rollup}}]}}}
    }


RUN_OK = {"__typename": "CheckRun", "status": "COMPLETED", "conclusion": "SUCCESS", "isRequired": True}


def _run(name: str, conclusion: str | None, *, status: str = "COMPLETED", required: bool = True) -> dict[str, Any]:
    return {"__typename": "CheckRun", "name": name, "status": status, "conclusion": conclusion, "isRequired": required}


@pytest.mark.parametrize(
    ("nodes", "truncated", "green"),
    [
        ([RUN_OK], False, True),
        ([RUN_OK, {"__typename": "StatusContext", "state": "SUCCESS", "isRequired": True}], False, True),
        ([RUN_OK, {**RUN_OK, "status": "IN_PROGRESS", "conclusion": None}], False, False),
        ([RUN_OK, {**RUN_OK, "conclusion": "FAILURE"}], False, False),
        ([{**RUN_OK, "isRequired": False}], False, False),  # no required check at all
        ([{**RUN_OK, "conclusion": "FAILURE", "isRequired": False}, RUN_OK], False, True),  # optional failure
        ([RUN_OK], True, False),
        # A required context is named; a re-run leaves several nodes under one name.
        ([_run("tests", "CANCELLED"), _run("tests", "SUCCESS")], False, True),
        ([_run("tests", "STALE"), _run("tests", "SUCCESS")], False, True),
        ([_run("tests", "CANCELLED")], False, False),  # superseded only: nothing ever verified it
        ([_run("tests", "CANCELLED"), _run("tests", "FAILURE")], False, False),
        ([_run("tests", "SUCCESS"), _run("tests", "FAILURE")], False, False),  # a later red run still blocks
        ([_run("tests", "CANCELLED"), _run("tests", None, status="IN_PROGRESS")], False, False),
        ([_run("quality-gate", "SUCCESS"), _run("tests", "CANCELLED")], False, False),  # per-name, not any-name
        ([_run("tests", "CANCELLED", required=False), _run("tests", "SUCCESS")], False, True),
    ],
)
def test_required_checks_green(nodes: list[dict[str, Any]], truncated: bool, green: bool) -> None:
    assert required_checks_green(_checks(nodes, truncated=truncated)) == (green, HEAD)


def test_superseded_cancelled_siblings_do_not_strand_a_green_head() -> None:
    """RD#4761: a CI-tier re-run cancelled ``tests``/``quality-gate`` before re-running them green.

    The rollup keeps the cancelled siblings next to the green ones, so judging every
    node separately reported the head as never green while GitHub said CLEAN.
    """
    nodes = [
        _run("frontend-required", "SUCCESS"),
        _run("tests", "CANCELLED"),
        _run("quality-gate", "CANCELLED"),
        _run("tests", "CANCELLED"),
        _run("quality-gate", "SUCCESS"),
        _run("tests", "SUCCESS"),
        _run("tests (3.11, 1, 1)", "SUCCESS", required=False),
        _run("ci-health-check", "CANCELLED", required=False),
    ]
    assert required_checks_green(_checks(nodes)) == (True, HEAD)


def test_review_prompt_pins_head_and_policy2_contract() -> None:
    c = Candidate("Tools", 7, HEAD)
    first, later = review_prompt(c, 1), review_prompt(c, 3)
    assert HEAD in first and "@aaaaaaa" in first and "[BLOCKING]" in first
    assert "Auto-intake round 3" in later and "Delta review" in later


class FakeStore:
    def list_runs_for_target(self, **_kw: Any) -> list[Any]:
        return []

    def get_run(self, run_id: str) -> None:
        return None

    def events_after(self, *_a: Any) -> list[Any]:
        return []


class FakeGitHub:
    """Serves the list, checks and PR queries; records anything else."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _node(self, number: int, head: str) -> dict[str, Any]:
        return {
            "number": number,
            "headRefOid": head,
            "title": "fix",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "mergeStateStatus": "CLEAN",
            "labels": {"pageInfo": {"hasNextPage": False}, "nodes": []},
            "autoMergeRequest": None,
            "mergeQueueEntry": None,
        }

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(query.split("(")[0].strip())
        if query.lstrip().startswith("mutation"):
            raise AssertionError("dry-run sent a GitHub mutation")
        if query == CHECKS_QUERY:
            head = APPROVED if variables["number"] == 2 else HEAD
            return _checks([RUN_OK], oid=head)
        if "pullRequests(states: OPEN" in query:
            nodes = [self._node(1, HEAD), self._node(2, APPROVED)]
            return {"repository": {"pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": nodes}}}
        number = variables["number"]
        head = APPROVED if number == 2 else HEAD
        node = self._node(number, head) | {"id": f"PR_{number}", "state": "OPEN", "body": ""}
        return {"repository": {"pullRequest": node}}

    def rest_get(self, path: str) -> Any:
        self.calls.append(f"GET {path}")
        if "/commits" in path:
            sha = APPROVED if "/pulls/2/" in path else HEAD
            return [
                {
                    "sha": sha,
                    "author": {"login": "d-sorgdeepseekagent[bot]"},
                    "commit": {
                        "message": "feat: seeded\n\nModel: deepseek-v4.1-flash",
                        "committer": {"date": "2020-01-01T00:00:00Z"},
                        "tree": {"sha": "e" * 40},
                    },
                    "parents": [{"sha": "0" * 40}],
                }
            ]
        return []


@pytest.fixture
def port(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[RDHubPort, FakeGitHub]:
    import gh_client

    from staff import dispatch_service, review

    async def no_write(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("dry-run made a GitHub REST write or dispatch")

    monkeypatch.setattr(gh_client, "post", no_write)
    monkeypatch.setattr(dispatch_service, "dispatch_staff_run", no_write)
    monkeypatch.setattr(review, "detect_author_provider", lambda *a, **k: "cursor-agent")
    settings = Settings(enabled=True, repos=("Tools",), ledger_path=tmp_path / "l.sqlite3")
    ledger = Ledger(settings.ledger_path)
    loop = asyncio.new_event_loop()
    notes: list[tuple[str, ...]] = []
    hub = RDHubPort(settings=settings, ledger=ledger, loop=loop, store=FakeStore(), notify=lambda *a: notes.append(a))
    fake = FakeGitHub()
    hub.graphql = fake.graphql  # type: ignore[method-assign]
    hub.rest_get = fake.rest_get  # type: ignore[method-assign]
    hub.armer = GitHubArmer(graphql=fake.graphql, rest_get=fake.rest_get)
    yield hub, fake
    loop.close()


def test_context_reflects_ledger_state(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, _fake = port
    hub.ledger.record_dispatch("Tools", 7, HEAD, run_id="run-1", round_no=1, provider="claude")
    c = hub._context(Candidate("Tools", 7, HEAD))
    assert (c.queued, c.reviewed, c.prior_runs, c.holds_available) == (True, False, 1, True)


def test_end_to_end_dry_run_makes_no_writes_and_no_dispatch(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, fake = port
    from staff.review_arm.ledger import Verdict

    hub.ledger.ingest(Verdict("Tools", 2, APPROVED, "approve", "claude", "run-0", "m", summary="ok a.py:1"))
    processor = VerdictProcessor(hub.ledger, hub, dry_run=True)  # type: ignore[arg-type]
    service = ReviewArmService(hub, enabled=True, dry_run=True, processor=processor, held_prs=frozenset())
    service.cycle()
    status = service.status()
    assert status["counts"] == {"review": 1, "arm": 1, "clean_unarmed": 2}, status
    assert not any(call.startswith("mutation") for call in fake.calls)
    assert hub.ledger.pending_dispatches() == []


# --- RD#4807: the live hub arm path fails closed without an exact-head PASS ---


def test_hub_arm_head_refuses_without_ledger_approve(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, fake = port
    out = hub.arm_head("Tools", 7, HEAD, holds=frozenset())
    assert (out.armed, out.detail) == (False, "no_exact_head_pass")
    assert not any(call.startswith("mutation") for call in fake.calls)


def test_hub_arm_head_refuses_after_blocking_verdict(port: tuple[RDHubPort, FakeGitHub]) -> None:
    from staff.review_arm.ledger import Verdict

    hub, fake = port
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "claude", "run-1", "m", summary="ok a.py:1"))
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "changes", "codex", "run-2", "m2", blocking=1, summary="x a.py:2"))
    out = hub.arm_head("Tools", 7, HEAD, holds=frozenset())
    assert (out.armed, out.detail) == (False, "no_exact_head_pass")
    assert not any(call.startswith("mutation") for call in fake.calls)


def test_hub_candidate_arm_refuses_without_ledger_approve(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, fake = port
    with pytest.raises(RuntimeError, match="no_exact_head_pass"):
        hub.arm(Candidate("Tools", 7, HEAD))
    assert not any(call.startswith("mutation") for call in fake.calls)


def test_hub_arm_head_with_ledger_approve_reaches_the_arm_mutation(port: tuple[RDHubPort, FakeGitHub]) -> None:
    from staff.review_arm.ledger import Verdict

    hub, fake = port
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "claude", "run-1", "m", summary="ok a.py:1"))
    out = hub.arm_head("Tools", 7, HEAD, holds=frozenset())
    assert "no_exact_head_pass" not in out.detail
    assert any(call.startswith("mutation") for call in fake.calls)


# --- RD#4807 review: an aged-out ledger approve must not loop on arm refusals ---


def _age_verdicts(hub: RDHubPort, hours: int) -> None:
    import sqlite3
    from datetime import UTC, datetime, timedelta

    stamp = (datetime.now(UTC) - timedelta(hours=hours)).isoformat()
    with sqlite3.connect(hub.ledger.path) as db:
        db.execute("UPDATE review_arm_events SET created_at=? WHERE kind='verdict'", (stamp,))


def test_context_expires_ledger_approval_past_pass_ttl(port: tuple[RDHubPort, FakeGitHub]) -> None:
    from staff.review_arm.ledger import Verdict

    hub, _fake = port
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "claude", "run-1", "m", summary="ok a.py:1"))
    fresh = hub._context(Candidate("Tools", 7, HEAD))
    assert (fresh.approved, fresh.approval_expired) == (True, False)
    _age_verdicts(hub, 73)
    stale = hub._context(Candidate("Tools", 7, HEAD))
    assert (stale.approved, stale.approval_expired) == (False, True)


# --- #4888: observation-only playbook shadow ---


def test_shadow_compare_reports_playbook_agreement_on_a_normal_arm(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, _fake = port
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "codex", "run-1", "sol", summary="ok a.py:1"))
    c = Candidate("Tools", 7, HEAD, checks_green=True)
    out = hub.shadow_compare(c, Decision("arm", "approved"))
    assert out is not None
    assert (out.tier, out.playbook_action, out.playbook_reason, out.agrees) == (
        "normal",
        "merge",
        "normal_one_pass",
        True,
    )
    assert out.as_dict()["policy_action"] == "arm"


def test_shadow_compare_flags_a_high_tier_head_the_policy_would_arm(
    port: tuple[RDHubPort, FakeGitHub],
) -> None:
    hub, _fake = port
    hub.ledger.ingest(Verdict("Tools", 7, HEAD, "approve", "codex", "run-1", "sol", summary="ok a.py:1"))
    hub.armer.file_paths = lambda _repo, _pr: ("backend/auth/tokens.py",)  # type: ignore[method-assign]
    out = hub.shadow_compare(Candidate("Tools", 7, HEAD, checks_green=True), Decision("arm", "approved"))
    assert out is not None
    assert (out.tier, "security" in out.classes, out.playbook_action, out.playbook_needed, out.agrees) == (
        "high",
        True,
        "review",
        1,
        False,
    )


def test_shadow_compare_returns_none_when_evidence_cannot_be_read(port: tuple[RDHubPort, FakeGitHub]) -> None:
    hub, _fake = port

    def boom(_repo: str, _pr: int) -> Any:
        raise OSError("GitHub unavailable")

    hub.armer.live = boom  # type: ignore[method-assign]
    assert hub.shadow_compare(Candidate("Tools", 7, HEAD, checks_green=True), Decision("arm", "approved")) is None
