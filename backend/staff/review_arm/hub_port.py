"""Concrete hub capabilities for review-arm: GitHub reads, dispatch, arm, relay, alerts.

Runs on the review-arm worker thread. Every async call (``gh_client``,
``dispatch_staff_run``) is submitted to the dashboard's own event loop, so the
shared GitHub client, its App auth and its rate-limit governor stay
authoritative. Writes happen only through :class:`RDHubPort` methods that the
service and processor never call in dry-run.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import replace
from typing import Any, TypeVar

from staff.review_arm.armer import ArmOutcome, GitHubArmer
from staff.review_arm.github_source import PR_PAGE_QUERY, GitHubSource, graphql_error_suffix
from staff.review_arm.intake import Backoff, Intake
from staff.review_arm.ledger import Ledger
from staff.review_arm.playbook_shadow import ShadowComparison, default_playbook, evaluate_shadow
from staff.review_arm.policy import Candidate, Decision, LiveHead
from staff.review_arm.settings import Settings
from staff.review_arm.verdicts import RunOutcome, extract_outcome

log = logging.getLogger(__name__)

ORG = "D-sorganization"
REVIEWER_ROLE = "code-reviewer"
REQUESTER = "staff:review-arm"
CALL_TIMEOUT = 180.0
COMMENT_LIMIT = 60_000
T = TypeVar("T")
Notify = Callable[[str, str, str, str], None]  # title, text, recommended_action, dedupe_key

CHECKS_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      headRefOid
      commits(last: 1) { nodes { commit { oid statusCheckRollup { contexts(first: 100) {
        pageInfo { hasNextPage }
        nodes {
          __typename
          ... on CheckRun { name status conclusion isRequired(pullRequestNumber: $number) }
          ... on StatusContext { context state isRequired(pullRequestNumber: $number) }
        }
      } } } } }
    }
  }
}"""
_GREEN_RUN = frozenset({"SUCCESS", "NEUTRAL", "SKIPPED"})
# A re-run — a CI-tier switch, a manual retry — leaves the superseded run in the rollup
# beside its replacement under one context name. Such a run never judged the head, so it
# neither satisfies nor fails the context (the rule ``staff.verification_types.ci_state``
# already applies); judging them one by one stranded green heads as ``required_checks_not_green``.
_UNVERDICTED_RUN = frozenset({"CANCELLED", "STALE"})


def _context_name(node: Mapping[str, Any]) -> str:
    """The identity GitHub keys a required check on: the check name, or legacy status context."""
    return str(node.get("name") or node.get("context") or "")


def _run_is_green(node: Mapping[str, Any]) -> bool:
    if node.get("__typename") == "CheckRun":
        return node.get("status") == "COMPLETED" and node.get("conclusion") in _GREEN_RUN
    return node.get("state") == "SUCCESS"


def _context_is_green(nodes: Iterable[Mapping[str, Any]]) -> bool:
    """A context passed: some run judged it, and every run that judged it was green.

    Fails closed both ways — a context whose only runs were superseded carries no
    evidence, and a pending or failed sibling is not excused by a green one.
    """
    counted = [n for n in nodes if str(n.get("conclusion") or "").upper() not in _UNVERDICTED_RUN]
    return bool(counted) and all(_run_is_green(n) for n in counted)


def required_checks_green(data: Mapping[str, Any]) -> tuple[bool, str]:
    """(green, commit oid): every required context passed and at least one exists.

    Mirrors ``gh pr checks --required`` in intake.py: no required check, a
    pending one, a failed one or a truncated list is not green. Rollup nodes are
    grouped by context name first, so a re-run's cancelled sibling is read as the
    supersession it is instead of blocking an otherwise green head.
    """
    pr = (data.get("repository") or {}).get("pullRequest") or {}
    nodes = ((pr.get("commits") or {}).get("nodes")) or []
    commit = (nodes[-1] or {}).get("commit") if nodes else None
    if not commit:
        return False, ""
    contexts = ((commit.get("statusCheckRollup") or {}).get("contexts")) or {}
    if (contexts.get("pageInfo") or {}).get("hasNextPage", True):
        return False, str(commit.get("oid") or "")
    by_context: dict[str, list[Mapping[str, Any]]] = {}
    for node in contexts.get("nodes") or []:
        if node.get("isRequired"):
            by_context.setdefault(_context_name(node), []).append(node)
    green = bool(by_context) and all(_context_is_green(runs) for runs in by_context.values())
    return green, str(commit.get("oid") or "")


def review_prompt(c: Candidate, round_no: int) -> str:
    """intake.py focus text plus the policy-2 output contract."""
    focus = (
        f"Auto-intake: exact-head review of {c.repo}#{c.pr} (green, mergeable, unreviewed at this head)."
        if round_no == 1
        else f"Auto-intake round {round_no}: new head {c.head_sha[:8]} since last review. Delta review; check "
        "earlier BLOCKING findings are fixed and no new BLOCKING defect."
    )
    return (
        f"Review PR #{c.pr} in {c.repo} at head {c.head_sha}. {focus} "
        "Preflight: read this PR's existing verdict comments and reviews first; if any "
        "FIX-NEEDED or BLOCKED verdict is still recorded at this exact head, do not approve "
        f"and do not arm it — a later PASS cannot retire it, so report the standing objection "
        f"and end with escalate (#4778). "
        "Tag every finding [BLOCKING] or [NONBLOCKING] and cite file:line; name the tests you ran or read. "
        "Read only: do not comment on, approve or merge the PR (the hub relays your final message). "
        f"End with 'STAFF_RESULT: review approve|changes|escalate #{c.pr} @{c.head_sha[:7]}'."
    )


class RDHubPort:
    def __init__(
        self,
        *,
        settings: Settings,
        ledger: Ledger,
        loop: asyncio.AbstractEventLoop,
        store: Any,
        notify: Notify,
    ) -> None:
        self._settings = settings
        self.ledger = ledger
        self._loop = loop
        self._store = store
        self._notify = notify
        self.armer = GitHubArmer(graphql=self.graphql, rest_get=self.rest_get)

    # ── loop bridge / GitHub ──
    def _await(self, coro: Coroutine[Any, Any, T]) -> T:
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(CALL_TIMEOUT)

    def graphql(self, query: str, variables: dict[str, Any]) -> Mapping[str, Any]:
        import gh_client  # noqa: PLC0415

        mutation = query.lstrip().startswith("mutation")
        try:
            payload = self._await(
                gh_client.post("graphql", json={"query": query, "variables": variables}, idempotent=not mutation)
            )
        except gh_client.GhRateLimited as exc:
            raise Backoff(f"GitHub rate limited; retry after {exc.retry_after_seconds}s") from exc
        if not isinstance(payload, Mapping) or payload.get("errors") or not isinstance(payload.get("data"), Mapping):
            raise OSError(f"GitHub GraphQL response unavailable{graphql_error_suffix(payload)}")
        return payload["data"]

    def rest_get(self, path: str) -> Any:
        import gh_client  # noqa: PLC0415

        try:
            return self._await(gh_client.get(path))
        except gh_client.GhRateLimited as exc:
            raise Backoff(f"GitHub rate limited; retry after {exc.retry_after_seconds}s") from exc

    def holds(self) -> frozenset[tuple[str, int]]:
        return self._settings.held_prs | self.ledger.holds()

    def shadow_compare(self, candidate: Candidate, decision: Decision) -> ShadowComparison | None:
        """Playbook view of this head beside ``decision``; ``None`` if evidence is unavailable.

        Observation only (#4888 slice 3): the caller journals the comparison and keeps
        ``decision`` unchanged. Reads live labels (risk classes can be label-driven) and
        the bounded changed-file walk; any read failure returns ``None`` so the journal
        records "unavailable" instead of a fabricated verdict. ``fixed_after_review`` is
        not claimed: on an ``arm`` decision the ledger already carries an exact-head
        approve, so the playbook's post-fix shortcut cannot change the requirement.
        """
        try:
            return evaluate_shadow(
                default_playbook(),
                repo=candidate.repo,
                labels=self.armer.live(candidate.repo, candidate.pr).labels,
                file_paths=self.armer.file_paths(candidate.repo, candidate.pr),
                approved_providers=self.ledger.approved_providers(candidate.repo, candidate.pr, candidate.head_sha),
                fixed_after_review=False,
                checks_green=candidate.checks_green,
                policy=decision,
                author_provider=candidate.author_provider,
                author_model=candidate.author_model,
            )
        except Exception:  # noqa: BLE001 — observation must never break a decision
            log.exception("review-arm: playbook shadow unavailable on %s#%s", candidate.repo, candidate.pr)
            return None

    # ── HubPort (intake side) ──
    def repos(self) -> tuple[str, ...]:
        """Full scan list so empty repos still stamp last_complete_scan (#4773)."""
        return self._settings.repos

    def candidates(self) -> Iterable[Candidate]:
        source = GitHubSource(
            context=self._context,
            confirm=self._confirm,
            query=lambda owner, repo, after: self.graphql(
                PR_PAGE_QUERY, {"owner": owner, "name": repo, "after": after}
            ),
        )
        return Intake(source, repos=self._settings.repos, held_prs=self.holds()).candidates()

    def _context(self, c: Candidate) -> Candidate:
        from staff import review  # noqa: PLC0415

        blocked, approved, approval_expired = self.ledger.approval_state(c.repo, c.pr, c.head_sha)
        attempts = self.ledger.attempts_at(c.repo, c.pr, c.head_sha)
        runs = self._store.list_runs_for_target(role=REVIEWER_ROLE, repo=c.repo, target_ref=f"PR #{c.pr}")
        other_review = review._already_reviewed(self._store, c.repo, c.pr, head_sha=c.head_sha)
        return replace(
            c,
            holds_available=True,
            held=(c.repo, c.pr) in self.holds(),
            blocked=blocked,
            approved=approved,
            approval_expired=approval_expired,
            queued=attempts["pending"] > 0 or other_review,
            reviewed=attempts["done"] > 0 or attempts["failed"] >= 2,
            prior_runs=max(self.ledger.rounds(c.repo, c.pr), len(runs)),
        )

    def _confirm(self, c: Candidate) -> Candidate:
        from staff import review  # noqa: PLC0415

        green, oid = required_checks_green(self.graphql(CHECKS_QUERY, {"owner": ORG, "name": c.repo, "number": c.pr}))
        author = review.detect_author_provider(
            c.repo,
            c.pr,
            store=self._store,
            gh_probe=review.GhCliCommitProbe(),
            author_login=c.author_login,
        )
        return replace(c, checks_green=green, checks_head=oid, author_provider=author or "")

    def refresh(self, candidate: Candidate) -> Candidate:
        live = self.armer.live(candidate.repo, candidate.pr)
        fresh = replace(
            candidate,
            head_sha=live.head_sha,
            state=live.state,
            draft=live.draft,
            labels=live.labels,
            title=live.title or candidate.title,
        )
        return self._confirm(self._context(fresh))

    def dispatch(self, candidate: Candidate, decision: Decision) -> None:
        from identity import Principal  # noqa: PLC0415
        from staff.dispatch_service import DispatchCommand, dispatch_staff_run  # noqa: PLC0415
        from staff.lane_preflight import check_lane_launch  # noqa: PLC0415

        # Script preflight before launch (#5684): eligible identity, no known
        # blocker, and never relaunch a head the ledger already blocked.
        preflight = check_lane_launch(
            lane_identity=REQUESTER,
            provider=decision.provider,
            repo=candidate.repo,
            pr=candidate.pr,
            head_sha=candidate.head_sha,
            blocked_heads=(candidate.head_sha,)
            if self.ledger.is_blocked(candidate.repo, candidate.pr, candidate.head_sha)
            else (),
            known_blockers=("held PR",) if (candidate.repo, candidate.pr) in self.holds() else (),
        )
        if not preflight.allowed:
            raise RuntimeError(
                f"lane launch preflight refused {candidate.repo}#{candidate.pr}: {'; '.join(preflight.reasons)}"
            )

        round_no = candidate.prior_runs + 1
        cmd = DispatchCommand(
            role=REVIEWER_ROLE,
            requested_by=REQUESTER,
            provider=decision.provider,
            repo=candidate.repo,
            pr=candidate.pr,
            prompt=review_prompt(candidate, round_no),
            requested_skill="fleet-review",
            dispatch_origin="review-arm",
            strict_provider=True,
            authority_code_read_only=True,
        )
        caller = Principal(id=REQUESTER, type="bot", name="RD review-arm", scopes=["staff.dispatch"])
        result = self._await(dispatch_staff_run(cmd, caller))
        run_id = str(((result or {}).get("run") or {}).get("id") or "")
        if not run_id:
            raise RuntimeError(f"dispatch returned no run for {candidate.repo}#{candidate.pr}")
        self.ledger.record_dispatch(
            candidate.repo,
            candidate.pr,
            candidate.head_sha,
            run_id=run_id,
            round_no=round_no,
            provider=decision.provider,
        )

    def arm(self, candidate: Candidate) -> None:
        out = self.arm_head(candidate.repo, candidate.pr, candidate.head_sha, holds=self.holds())
        self.ledger.record_arm(candidate.repo, candidate.pr, candidate.head_sha, armed=out.armed, detail=out.detail)
        if not out.armed:
            raise RuntimeError(f"not armed: {out.detail}")

    def escalate(self, candidate: Candidate, reason: str) -> None:
        """Intake escalation (round cap, unknown author): deduplicated per head and reason."""
        c = candidate
        if self.ledger.record_escalation(c.repo, c.pr, c.head_sha, reason):
            self.send_escalation(c.repo, c.pr, c.head_sha, reason, f"{c.prior_runs} prior review rounds")

    def send_escalation(self, repo: str, pr: int, head: str, reason: str, detail: str) -> None:
        """Notify the owner; the caller has already recorded (deduplicated) it."""
        self._notify(
            f"review-arm needs owner: {repo}#{pr}",
            f"{repo}#{pr} @{head[:8]}: {reason} ({detail}); review-arm will not re-dispatch it.",
            "Dieter: decide (fix, override the head, or hold); review-arm stops looping on this PR.",
            f"review-arm:{repo}#{pr}@{head[:12]}:{reason}",
        )

    # ── ProcessorPort (verdict side) ──
    def run_outcome(self, run_id: str) -> RunOutcome:
        rec = self._store.get_run(run_id)
        if rec is None:
            return RunOutcome("no_verdict")
        events: list[dict[str, Any]] = []
        after = 0
        while True:
            page = self._store.events_after(run_id, after, 500)
            events += page
            if len(page) < 500:
                break
            after = int(page[-1]["seq"])
        return extract_outcome(str(rec.status or ""), str(rec.outcome or ""), events)

    def live(self, repo: str, pr: int) -> LiveHead:
        return self.armer.live(repo, pr)

    def arm_head(self, repo: str, pr: int, head: str, *, holds: frozenset[tuple[str, int]]) -> ArmOutcome:
        """Arm only with the ledger's exact-head approve as evidence; none means refusal (#4807)."""
        return self.armer.arm(repo, pr, head, holds=holds, review_passes=self.ledger.review_passes(repo, pr, head))

    def post_findings(self, repo: str, pr: int, head: str, run_id: str, text: str) -> None:
        from staff.review_arm.relay_publish import RelayPublishError, publish_review_relay  # noqa: PLC0415

        run = self._store.get_run(run_id)
        reviewer_model = str(getattr(run, "model", "") or "") if run is not None else ""
        try:
            publish_review_relay(
                repo=repo,
                pr=pr,
                head=head,
                run_id=run_id,
                text=text,
                outcome=self.run_outcome(run_id),
                reviewer_model=reviewer_model,
            )
        except RelayPublishError as exc:
            self.send_escalation(repo, pr, head, "relay_publisher_mismatch", f"{run_id}: {exc}")
            raise


class ProcessorAdapter:
    """Adapts :class:`RDHubPort` to the processor's port names."""

    def __init__(self, port: RDHubPort) -> None:
        self._port = port

    def run_outcome(self, run_id: str) -> RunOutcome:
        return self._port.run_outcome(run_id)

    def live(self, repo: str, pr: int) -> LiveHead:
        return self._port.live(repo, pr)

    def arm(self, repo: str, pr: int, head: str, *, holds: frozenset[tuple[str, int]]) -> ArmOutcome:
        return self._port.arm_head(repo, pr, head, holds=holds)

    def post_findings(self, repo: str, pr: int, head: str, run_id: str, text: str) -> None:
        self._port.post_findings(repo, pr, head, run_id, text)

    def escalate(self, repo: str, pr: int, head: str, reason: str, detail: str) -> None:
        self._port.send_escalation(repo, pr, head, reason, detail)
