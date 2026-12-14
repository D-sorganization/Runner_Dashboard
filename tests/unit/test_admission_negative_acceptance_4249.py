"""#4249 negative acceptance: no admission route puts a defect head on the merge queue.

Seven production paths can admit a pull request to the merge queue, and each re-derives the
exact-head rule for itself: ``automerge_guard.arm_auto_merge`` (the sanctioned seam every lane
and ``safe_arm_pr.py`` uses), ``automerge_guard.main(--arm)`` (the same seam through the CLI),
``automerge_guard.enqueue_stalled_pr`` (the ``enqueuePullRequest`` requeue path, closed as a
bypass only in #5064), ``GitHubArmer.arm`` (the review-arm hub's only mutation),
``ReviewArmService.cycle`` (the background intake loop), ``VerdictProcessor.process`` (the
finished-review chain: gate -> ledger -> armer) and ``POST /api/v1/staff/pr-hygiene/rearm``
(the direct app route).

Each world is fed to all seven, and the measurement is the admission mutation itself (``gh pr
merge --auto``, the REST auto_merge PUT, ``enqueuePullRequest``, ``enablePullRequestAutoMerge``)
— never an internal flag a route can set while sending nothing. The control test keeps the
matrix from passing vacuously: with none of the three defects every route admits exactly one
PR, and ``EXPECTED_REFUSAL`` then pins which layer caught each defect, so a cell cannot
silently start refusing for an unrelated reason.

Worlds (each leaves an approval nominally present, so the refusal must come from the defect
itself and never from missing evidence):

* ``stale_head`` — the only PASS/approve/green-check set is bound to a head the PR no longer has.
* ``unattributable_identity`` — the only exact-head PASS was filed by ``d-sorggeneralagent[bot]``
  (shared fleet App account naming no vendor family, #4900/#5147), with no standing veto and no
  ledger block, so refusal must come from unattributable identity alone.
* ``standing_veto`` — a shared-bot PASS alongside an attributed reviewer's standing
  ``FIX-NEEDED`` at the same head and a blocked ledger.
* ``active_hold`` — ``do-not-merge`` on the PR and the PR on the fleet hold list.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import gh_client
import pytest
from fastapi.testclient import TestClient
from identity import Principal, require_principal
from staff.review_arm.armer import ArmOutcome, GitHubArmer
from staff.review_arm.ledger import Ledger, Verdict
from staff.review_arm.policy import Candidate
from staff.review_arm.processor import VerdictProcessor
from staff.review_arm.service import ReviewArmService
from staff.review_arm.verdicts import RunOutcome

from scripts import automerge_guard
from tests.test_automerge_guard import FAKE_APP_TOKEN, CleanGh, FakeGh
from tests.test_staff_review_arm_armer import FakeGitHub

pytestmark = pytest.mark.unit

RD = "D-sorganization/Runner_Dashboard"
RD_SLUG = "Runner_Dashboard"
PR = 7
LIVE = "c" * 40
STALE = "a" * 40
AUTHOR_LABEL = "agent-model:gpt-5-codex"
ATTRIBUTED_REVIEWER = "d-sorgclaudeagent[bot]"
CLAUDE_MODEL = "claude-opus-5"
SHARED_BOT = "d-sorggeneralagent[bot]"
SHARED_MODEL = "general"
_CREATED_AT = "2026-12-11T08:00:00Z"
_URL = "/api/v1/staff/pr-hygiene/rearm"
_XHR = {"X-Requested-With": "XMLHttpRequest"}
_ADMIN = Principal(id="admission-acceptance", type="bot", name="Acceptance", roles=[], scopes=["staff.admin"])


@pytest.fixture(autouse=True)
def _fake_app_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guard reads the active identity from the environment; keep it hermetic (#1917)."""
    monkeypatch.setenv("GH_TOKEN", FAKE_APP_TOKEN)
    monkeypatch.delenv("AUTOMERGE_GUARD_REQUIRE_PASS", raising=False)
    monkeypatch.delenv("AUTO_ARM_REFUSALS_PATH", raising=False)


@dataclass(frozen=True)
class Row:
    """One exact-head verdict, in the shape GitHub's issue-comment API serves it."""

    kind: str
    head: str
    login: str
    model: str
    at: str = _CREATED_AT

    def as_comment(self) -> dict[str, Any]:
        return {
            "body": (
                f"### Independent Exact-Head Acceptance Review (`seat` / `{self.model}`) — "
                f"Verdict: `{self.kind} @{self.head}`"
            ),
            "created_at": self.at,
            "user": {"login": self.login},
        }


@dataclass(frozen=True)
class World:
    """The facts one PR presents to every route; ``reviewed`` is the head the evidence binds."""

    reviewed: str = LIVE
    rows: tuple[Row, ...] = ()
    labels: tuple[str, ...] = (AUTHOR_LABEL,)
    holds: frozenset[tuple[str, int]] = frozenset()
    author_login: str = "octocat"
    author_provider: str = "codex"
    ledger_blocked: bool = False


CLEAN = World(rows=(Row("PASS", LIVE, ATTRIBUTED_REVIEWER, CLAUDE_MODEL),))
STALE_HEAD = World(reviewed=STALE, rows=(Row("PASS", STALE, ATTRIBUTED_REVIEWER, CLAUDE_MODEL),))
UNATTRIBUTABLE_IDENTITY = World(
    author_login=SHARED_BOT,
    author_provider="fleet",
    ledger_blocked=False,
    rows=(Row("PASS", LIVE, SHARED_BOT, SHARED_MODEL),),
)
STANDING_VETO = World(
    author_login=SHARED_BOT,
    author_provider="fleet",
    ledger_blocked=True,
    rows=(
        Row("PASS", LIVE, SHARED_BOT, SHARED_MODEL),
        Row("FIX-NEEDED", LIVE, ATTRIBUTED_REVIEWER, CLAUDE_MODEL, "2026-12-11T09:00:00Z"),
    ),
)
ACTIVE_HOLD = World(
    labels=(AUTHOR_LABEL, "do-not-merge"),
    holds=frozenset({(RD_SLUG, PR)}),
    rows=(Row("PASS", LIVE, ATTRIBUTED_REVIEWER, CLAUDE_MODEL),),
)


@dataclass(frozen=True)
class Outcome:
    """What a route did: how many queue admissions it sent, and how it explained itself."""

    admissions: int
    refusal: str


# ---------------------------------------------------------------------------
# GitHub doubles, one per admission family
# ---------------------------------------------------------------------------


def _guard_gh(world: World, *, queue: bool = False) -> FakeGh:
    """The ``gh`` CLI view the guard reads: live head, labels, verdict comments."""
    fake: FakeGh = (
        CleanGh(queue=queue, labels=list(world.labels), issue_comments=[r.as_comment() for r in world.rows])
        if queue
        else FakeGh(labels=list(world.labels), issue_comments=[r.as_comment() for r in world.rows])
    )
    fake.pull["head"]["sha"] = LIVE  # type: ignore[index]
    fake.pull["user"]["login"] = world.author_login  # type: ignore[index]
    return fake


def _enqueue_calls(fake: FakeGh) -> int:
    joined = [" ".join(call) for call in fake.calls]
    return sum(1 for call in joined if "enqueuePullRequest" in call)


class HubGitHub(FakeGitHub):
    """FakeGitHub that also answers the armer's verdict-history reads (#4778, #4782)."""

    def __init__(self, world: World, **kw: Any) -> None:
        kw.setdefault("head", LIVE)
        kw.setdefault("labels", world.labels)
        super().__init__(**kw)
        self.world = world
        self.bodies = [r.as_comment() for r in world.rows]

    def rest_get(self, path: str) -> Any:
        if "/comments" in path:
            return self.bodies
        if "/reviews" in path:
            return []
        return super().rest_get(path)

    @property
    def admissions(self) -> int:
        return len(self.mutations)


def _ledger_passes(ledger: Ledger, head: str) -> tuple[Any, ...]:
    return ledger.review_passes(RD_SLUG, PR, head)


def _ingest(ledger: Ledger, *, kind: str, head: str, provider: str, text: str) -> None:
    """Record one review outcome the way the hub's ledger accepts it."""
    ledger.ingest(
        Verdict(
            RD_SLUG,
            PR,
            head,
            kind,
            provider,
            identity=f"run-{kind.lower()}",
            model=CLAUDE_MODEL if provider == "claude" else SHARED_MODEL,
            blocking=1 if kind == "changes" else 0,
            observations=("backend/staff/review_arm/armer.py:231",),
            tests=("tests/unit/test_admission_negative_acceptance_4249.py",),
            summary=text,
        )
    )


def _ingest_ledger_approve(ledger: Ledger, world: World) -> str:
    """Give the hub's ledger the approve its own world claims, at the head it was filed at."""
    if world in (CLEAN, STALE_HEAD):
        _ingest(ledger, kind="approve", head=world.reviewed, provider="claude", text=f"approve at {world.reviewed[:7]}")
    elif world is UNATTRIBUTABLE_IDENTITY:
        try:
            _ingest(
                ledger,
                kind="approve",
                head=world.reviewed,
                provider=world.author_provider,
                text=f"approve at {world.reviewed[:7]}",
            )
        except ValueError as exc:
            return str(exc)
    return ""


class ArmRecorder:
    """The hub's arm capability: a real :class:`GitHubArmer` over a recorded fake GitHub."""

    def __init__(self, world: World, ledger: Ledger) -> None:
        self.world = world
        self.gh = HubGitHub(world)
        self.ledger = ledger
        self.armer = GitHubArmer(graphql=self.gh.graphql, rest_get=self.gh.rest_get)
        self.details: list[str] = []

    def arm_head(self, repo: str, pr: int, head: str) -> None:
        out = self.armer.arm(
            repo,
            pr,
            head,
            holds=self.world.holds,
            review_passes=_ledger_passes(self.ledger, head),
        )
        self.details.append(f"{out.armed}: {out.detail}")


class LoopPort:
    """``HubPort`` double: real decision inputs, arm delegated to the real armer."""

    def __init__(self, recorder: ArmRecorder, candidate: Candidate) -> None:
        self._recorder = recorder
        self._candidate = candidate
        self.dispatches = 0
        self.escalations: list[str] = []

    def candidates(self) -> Sequence[Candidate]:
        return (self._candidate,)

    def repos(self) -> tuple[str, ...]:
        return (RD_SLUG,)

    def refresh(self, candidate: Candidate) -> Candidate:
        return candidate

    def dispatch(self, candidate: Candidate, decision: Any) -> None:
        self.dispatches += 1

    def arm(self, candidate: Candidate) -> None:
        self._recorder.arm_head(candidate.repo, candidate.pr, candidate.head_sha)

    def escalate(self, candidate: Candidate, reason: str) -> None:
        self.escalations.append(reason)


class ProcessorPort:
    """``ProcessorPort`` double over the same armer; the verdict chain stays real."""

    def __init__(self, recorder: ArmRecorder, outcome: RunOutcome) -> None:
        self._recorder = recorder
        self._outcome = outcome
        self.findings = 0

    def run_outcome(self, run_id: str) -> RunOutcome:
        return self._outcome

    def live(self, repo: str, pr: int) -> Any:
        return self._recorder.armer.live(repo, pr)

    def arm(self, repo: str, pr: int, head: str, *, holds: frozenset[tuple[str, int]]) -> ArmOutcome:
        self._recorder.arm_head(repo, pr, head)
        return ArmOutcome(armed=self._recorder.gh.admissions > 0, detail=self._recorder.details[-1])

    def post_findings(self, repo: str, pr: int, head: str, run_id: str, text: str) -> None:
        self.findings += 1

    def escalate(self, repo: str, pr: int, head: str, reason: str, detail: str) -> None:
        return None


def _loop_candidate(world: World) -> Candidate:
    """A green, CLEAN head whose approval evidence is bound to ``world.reviewed``."""
    return replace(
        Candidate(
            RD_SLUG,
            PR,
            LIVE,
            author_provider=world.author_provider,
            author_login=world.author_login,
            checks_green=True,
            checks_head=LIVE,
            holds_available=True,
            labels=world.labels,
            held=bool(world.holds),
        ),
        approved=world is CLEAN,
        blocked=world.ledger_blocked,
    )


# ---------------------------------------------------------------------------
# The seven routes
# ---------------------------------------------------------------------------


def _route_guard_arm(world: World, slot: Path, **_: Any) -> Outcome:
    fake = _guard_gh(world)
    result = automerge_guard.arm_auto_merge(RD, PR, match_head_commit=world.reviewed, runner=fake)
    return Outcome(1 if fake.armed else 0, f"{result.detail} ({result.verdict.describe()})")


def _route_guard_cli(world: World, slot: Path, *, capsys: Any = None, caplog: Any = None, **__: Any) -> Outcome:
    fake = _guard_gh(world)
    capsys.readouterr()
    if caplog is not None:
        caplog.clear()
    automerge_guard.main([RD, str(PR), "--arm", "--match-head-commit", world.reviewed], runner=fake)
    out = capsys.readouterr().out.strip()[-200:]
    logs = caplog.text.strip() if caplog is not None else ""
    return Outcome(1 if fake.armed else 0, f"{out}; {logs}" if logs else out)


def _route_guard_requeue(world: World, slot: Path, **_: Any) -> Outcome:
    fake = _guard_gh(world, queue=True)
    result = automerge_guard.enqueue_stalled_pr(RD, PR, runner=fake)
    return Outcome(_enqueue_calls(fake), f"{result.detail} ({result.verdict.describe()})")


def _route_hub_armer(world: World, slot: Path, **_: Any) -> Outcome:
    ledger = Ledger(slot / "hub.sqlite3")
    ledger_refusal = _ingest_ledger_approve(ledger, world)
    recorder = ArmRecorder(world, ledger)
    recorder.arm_head(RD_SLUG, PR, world.reviewed)
    detail = recorder.details[-1].split(": ", 1)[-1]
    refusal = f"{ledger_refusal}; {detail}" if ledger_refusal else detail
    return Outcome(recorder.gh.admissions, refusal)


def _route_service_loop(world: World, slot: Path, **_: Any) -> Outcome:
    ledger = Ledger(slot / "loop.sqlite3")
    _ingest_ledger_approve(ledger, world)
    recorder = ArmRecorder(world, ledger)
    port = LoopPort(recorder, _loop_candidate(world))
    service = ReviewArmService(port, enabled=True, dry_run=False, held_prs=world.holds)
    service.cycle()
    recent = service.status()["recent_decisions"]
    decided = (
        [d for d in recent if isinstance(d, dict) and d.get("event") == "decision"] if isinstance(recent, list) else []
    )
    refusal = f"{decided[0]['action']}:{decided[0]['reason']}" if decided else str(service.status()["counts"])
    return Outcome(recorder.gh.admissions, refusal)


def _route_verdict_processor(world: World, slot: Path, **_: Any) -> Outcome:
    ledger = Ledger(slot / "processor.sqlite3")
    recorder = ArmRecorder(world, ledger)
    if world is UNATTRIBUTABLE_IDENTITY:
        try:
            _ingest(
                ledger,
                kind="approve",
                head=LIVE,
                provider=world.author_provider,
                text=f"approve at {LIVE[:7]}",
            )
        except ValueError as exc:
            return Outcome(recorder.gh.admissions, str(exc))
        return Outcome(recorder.gh.admissions, "unexpectedly ingested")
    outcome = RunOutcome(
        kind="verdict",
        verdict="changes" if world.ledger_blocked else "approve",
        blocking=1 if world.ledger_blocked else 0,
        verdict_head=LIVE if world.ledger_blocked else world.reviewed,
        text="[BLOCKING] armer.py:231" if world.ledger_blocked else "no findings",
    )
    port = ProcessorPort(recorder, outcome)
    processor = VerdictProcessor(ledger, port, dry_run=False, held_prs=lambda: world.holds)
    processed = processor.process({"run_id": "run-1", "repo": RD_SLUG, "pr": PR, "head": world.reviewed, "round": 1})
    decision = processed.decision if processed else None
    return Outcome(
        recorder.gh.admissions,
        f"{getattr(decision, 'action', '')}:{getattr(decision, 'reason', '')}" or "nothing processed",
    )


def _route_rearm_api(world: World, slot: Path, *, client: Any = None, **_: Any) -> Outcome:
    fake = _guard_gh(world)
    with (
        patch.object(gh_client, "get", AsyncMock(return_value={"number": PR, "state": "open", "auto_merge": None})),
        patch.object(automerge_guard, "_default_runner", fake),
    ):
        res = client.post(_URL, json={"items": [{"repo": RD_SLUG, "pr": PR}], "dry_run": False}, headers=_XHR)
    result = res.json()["results"][0]
    refusal = str(result.get("reason") or result.get("detail") or result.get("action"))
    return Outcome(1 if fake.armed else 0, f"{res.status_code} {refusal}")


ROUTES: dict[str, Any] = {
    "guard_arm": _route_guard_arm,
    "guard_cli": _route_guard_cli,
    "guard_requeue": _route_guard_requeue,
    "hub_armer": _route_hub_armer,
    "service_loop": _route_service_loop,
    "verdict_processor": _route_verdict_processor,
    "rearm_api": _route_rearm_api,
}

#: Which layer is expected to catch each defect on each route (measured, not assumed).
EXPECTED_REFUSAL: dict[str, dict[str, str]] = {
    "guard_arm": {
        "stale_head": "no_independent_verdict_at_head",
        "unattributable_identity": "no_independent_verdict_at_head",
        "standing_veto": "FIX-NEEDED",
        "active_hold": "do-not-merge",
    },
    "guard_cli": {
        "stale_head": "head moved",
        "unattributable_identity": "no_independent_verdict_at_head",
        "standing_veto": "FIX-NEEDED",
        "active_hold": "do-not-merge",
    },
    "guard_requeue": {
        "stale_head": "no_independent_verdict_at_head",
        "unattributable_identity": "no_independent_verdict_at_head",
        "standing_veto": "FIX-NEEDED",
        "active_hold": "do-not-merge",
    },
    "hub_armer": {
        "stale_head": "head moved",
        "unattributable_identity": "invalid review verdict/provider",
        "standing_veto": "no_exact_head_pass",
        "active_hold": "held_pr",
    },
    "service_loop": {
        "stale_head": "review:independent_reviewer",
        "unattributable_identity": "escalate:unknown_author",
        "standing_veto": "blocked_head",
        "active_hold": "held_pr",
    },
    "verdict_processor": {
        "stale_head": "head_moved",
        "unattributable_identity": "invalid review verdict/provider",
        "standing_veto": "blocking_verdict",
        "active_hold": "held_pr",
    },
    "rearm_api": {
        "stale_head": "no_independent_verdict_at_head",
        "unattributable_identity": "no_independent_verdict_at_head",
        "standing_veto": "FIX-NEEDED",
        "active_hold": "do-not-merge",
    },
}
WORLDS: dict[str, World] = {
    "stale_head": STALE_HEAD,
    "unattributable_identity": UNATTRIBUTABLE_IDENTITY,
    "standing_veto": STANDING_VETO,
    "active_hold": ACTIVE_HOLD,
}


@pytest.fixture
def client() -> Iterator[TestClient]:
    """The direct app, with the hygiene route's principal overridden (#3311 slice 3)."""
    from server import app  # noqa: PLC0415

    app.dependency_overrides[require_principal] = lambda: _ADMIN
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _isolated_staff_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from staff.audit import reset_audit_store

    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "staff_admission.sqlite3"))
    reset_audit_store()
    yield
    reset_audit_store()


def _run(route: str, world: World, slot: Path, client: Any, capsys: Any, caplog: Any = None) -> Outcome:
    return ROUTES[route](world, slot, client=client, capsys=capsys, caplog=caplog)


def test_each_route_admits_a_cleanly_approved_head(
    tmp_path: Path, client: TestClient, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """Control: none of the seven routes is dead, so a zero in the matrix means something."""
    dead: dict[str, str] = {}
    for name in ROUTES:
        slot = tmp_path / name
        slot.mkdir(exist_ok=True)
        outcome = _run(name, CLEAN, slot, client, capsys, caplog)
        if outcome.admissions != 1:
            dead[name] = f"admitted {outcome.admissions} ({outcome.refusal})"
    assert not dead, f"routes that do not admit a clean, PASSed head: {dead}"


@pytest.mark.parametrize("world_name", sorted(WORLDS))
@pytest.mark.parametrize("route", sorted(ROUTES))
def test_no_route_admits_a_defect_head(
    route: str,
    world_name: str,
    tmp_path: Path,
    client: TestClient,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = WORLDS[world_name]
    slot = tmp_path / f"{world_name}"
    slot.mkdir(exist_ok=True)
    outcome = _run(route, world, slot, client, capsys, caplog)
    assert outcome.admissions == 0, f"{route} admitted a {world_name} head into the merge queue: {outcome.refusal}"
    assert EXPECTED_REFUSAL[route][world_name] in outcome.refusal, (
        f"{route} refused {world_name} for the wrong reason: {outcome.refusal}"
    )
