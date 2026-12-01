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
import time
from collections.abc import Callable, Coroutine, Iterable, Mapping
from dataclasses import replace
from typing import Any, TypeVar

from staff.review_arm.armer import ArmOutcome, GitHubArmer
from staff.review_arm.github_source import PR_PAGE_QUERY, GitHubSource, graphql_error_suffix
from staff.review_arm.intake import Backoff, Intake
from staff.review_arm.ledger import Ledger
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


#: Seat the hub files a relayed verdict under, so the comment says the model reviewed it, not the hub.
RELAY_SEAT = "review-arm"


def relay_marker(*, head: str, outcome: RunOutcome, reviewer_model: str) -> str:
    """The Signal 5 marker block for a relayed approve, or ``""`` when the relay proves nothing.

    A reviewer's ``STAFF_RESULT: review approve #<pr> @<head7>`` is the verdict review-arm arms
    on, but Signal 5 (``shared_scripts/independent_exact_head_review.py``, read by
    ``scripts/automerge_guard.py --arm``) parses only the marker heading. So the verbatim relay
    RD #4821 made veto-free carried no approval either, and an arm on that head refused with
    ``no independent exact-head verdict at current head`` (RM #3140, RD #4813 head
    ``894254811d``) although a cross-provider reviewer had approved it at that exact commit.

    Post: the marker binds only what this run stated — no marker for a non-approve outcome, for
    a verdict pinned to a head other than ``head``, or for a run that recorded no model. The
    last of those is deliberate: ``build_independent_verdict_comment_body`` falls back to the
    literal ``"unknown"``, and ``models_are_independent`` is plain string inequality, so a
    fabricated token would be independent of every author and make a relay a self-service PASS.
    """
    if outcome.kind != "verdict" or outcome.verdict != "approve":
        return ""
    full = (head or "").strip().lower()
    pin = (outcome.verdict_head or "").strip().lower()
    if len(full) < 7 or len(pin) < 7 or not full.startswith(pin):
        return ""
    model = (reviewer_model or "").strip()
    if not model:
        return ""
    from staff.independent_exact_head_verdict import build_independent_verdict_comment_body  # noqa: PLC0415

    return build_independent_verdict_comment_body(verdict="PASS", head_sha=full, reviewer_model=model, seat=RELAY_SEAT)


def build_relay_body(*, run_id: str, head: str, text: str, outcome: RunOutcome, reviewer_model: str) -> str:
    """The findings-relay comment: the reviewer's output verbatim, then its bindable marker.

    The marker is appended rather than prefixed because Signal 5 scans the raw body and keeps
    the *last* verdict token: a round-2 relay quotes the objection its push resolved
    (``FIX-NEEDED@<old head>``), and a marker above that prose loses the comment to it — the
    same arm refusal, reproduced on the head the reviewer just approved. The verbatim text is
    shortened instead, so the cap cannot truncate away the only part any gate can read.
    """
    relay = f"Exact-head review relay ({run_id}) at `{head[:8]}`; the reviewer's final output verbatim:\n\n{text}"
    marker = relay_marker(head=head, outcome=outcome, reviewer_model=reviewer_model)
    if not marker:
        return relay[:COMMENT_LIMIT]
    return f"{relay[: max(0, COMMENT_LIMIT - len(marker) - 2)]}\n\n{marker}"


#: Owner-facing reason a relayed marker reached the thread without binding anything.
RELAY_PUBLISHER_REASON = "relay_publisher_mismatch"


class RelayPublisherMismatch(RuntimeError):
    """A relay was sent with a marker that the stored comment does not actually carry.

    Post: raised only for a relay that carried a marker, so a prose-only relay — which binds nothing
    by design, and is what RD #4821 protects — never reaches this error.
    """


def relay_publish_defect(stored: Mapping[str, Any], *, head: str, marker: str) -> str:
    """``""`` when GitHub's stored relay comment really binds ``marker``; else why it binds nothing.

    Signal 5 (``shared_scripts/independent_exact_head_review.py``) drops a comment whose author is
    outside ``TRUSTED_INDEPENDENT_REVIEWER_LOGINS``, while ``gh_client`` falls back to the hub's
    ``GH_TOKEN`` whenever its App token exchange fails. So the same write can land as a personal login
    and leave an inert PASS on the thread: RD #4836 comment 7320368722 carries this relay's
    ``review-arm`` marker yet GitHub credits ``dieterolson``, and ``automerge_guard --arm`` still
    refuses that head. A POST's 201 says nothing about the author; the stored record gets certified.

    Pre: ``stored`` is one GitHub issue-comment payload (it carries ``user`` and ``body``).
    """
    if not marker:
        return ""
    from staff.independent_exact_head_verdict import INDEPENDENT_REVIEW_MARKER  # noqa: PLC0415
    from staff.staff_github_pr_review import is_runner_dashboard_bot_review, review_user_login  # noqa: PLC0415

    if not is_runner_dashboard_bot_review(stored):
        return f"published as {review_user_login(stored) or 'an unreadable login'}, not the hub App bot"
    body = str(stored.get("body") or "")
    if INDEPENDENT_REVIEW_MARKER not in body or f"PASS @{head.strip().lower()}" not in body:
        return "stored comment carries no PASS marker at the reviewed head"
    return ""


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

    # ── HubPort (intake side) ──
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

        blocked, approved = self.ledger.state(c.repo, c.pr, c.head_sha)
        attempts = self.ledger.attempts_at(c.repo, c.pr, c.head_sha)
        runs = self._store.list_runs_for_target(role=REVIEWER_ROLE, repo=c.repo, target_ref=f"PR #{c.pr}")
        other_review = review._already_reviewed(self._store, c.repo, c.pr, head_sha=c.head_sha)
        return replace(
            c,
            holds_available=True,
            held=(c.repo, c.pr) in self.holds(),
            blocked=blocked,
            approved=approved,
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
        out = self.armer.arm(candidate.repo, candidate.pr, candidate.head_sha, holds=self.holds())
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
        return self.armer.arm(repo, pr, head, holds=holds)

    def post_findings(self, repo: str, pr: int, head: str, run_id: str, text: str) -> None:
        import gh_client  # noqa: PLC0415

        run = self._store.get_run(run_id)
        reviewer_model = str(getattr(run, "model", "") or "")
        outcome = self.run_outcome(run_id)
        marker = relay_marker(head=head, outcome=outcome, reviewer_model=reviewer_model)
        body = build_relay_body(run_id=run_id, head=head, text=text, outcome=outcome, reviewer_model=reviewer_model)
        created = self._await(gh_client.post(f"/repos/{ORG}/{repo}/issues/{pr}/comments", json={"body": body}))
        if not marker:
            return
        defect = self._certify_relay(repo, pr, head, marker, created)
        if defect:
            self.send_escalation(repo, pr, head, RELAY_PUBLISHER_REASON, f"{run_id} relay {defect}")
            raise RelayPublisherMismatch(f"{repo}#{pr} @{head[:8]}: relayed marker binds nothing — {defect}")

    def _certify_relay(self, repo: str, pr: int, head: str, marker: str, created: Any) -> str:
        """Read the stored relay back from GitHub until it proves its publisher; "" when it does.

        A read straight after a write can miss it, so the record gets the hub's own verdict read-back
        budget (#4249, reused rather than a second tuned constant). A relay that cannot be read back
        at all is uncertified, never certified; the last defect seen is what the caller reports.
        """
        import gh_client  # noqa: PLC0415
        from staff.independent_exact_head_verdict import READ_BACK_ATTEMPTS, READ_BACK_DELAY_SECONDS  # noqa: PLC0415

        comment_id = created.get("id") if isinstance(created, Mapping) else None
        if not isinstance(comment_id, int) or comment_id <= 0:
            return "post returned no comment id, so the stored relay cannot be read back"
        defect = "stored relay could not be read back"
        for attempt in range(READ_BACK_ATTEMPTS):
            if attempt:
                time.sleep(READ_BACK_DELAY_SECONDS)
            try:
                stored = self._await(gh_client.get(f"/repos/{ORG}/{repo}/issues/comments/{comment_id}"))
            except Exception:  # noqa: BLE001 — an unreadable relay proves nothing
                continue
            if not isinstance(stored, Mapping):
                continue
            defect = relay_publish_defect(stored, head=head, marker=marker)
            if not defect:
                return ""
        return defect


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
