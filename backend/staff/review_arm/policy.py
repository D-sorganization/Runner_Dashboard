"""Pure intake and arm preconditions for #4249; no GitHub mutations.

#4816 adds the runtime-only review-admission priority over the same inputs.
"""

from __future__ import annotations

import re
import statistics
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from coordination.merge_shepherd import HOLD_LABELS, PRCandidate, ShepherdAction, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import HeadReviewPass, _login_provider
from staff.review import PROVIDER_FAMILY

# Fleet arm intake holds (review-arm only); merge-shepherd tokens live in merge_shepherd_holds.py.
HOLD_LABELS = HOLD_LABELS | frozenset(
    {
        "c3",
        "on-hold",
        "on hold",
        "sidekick packaging",
        "sidekick-packaging",
        "assessment board",
        "assessment-board",
    }
)
HELD_PRS = frozenset(
    {
        ("Gasification_Model", 5873),
        ("Tools_Private", 2230),
        ("Repository_Management", 2796),
        ("Repository_Management", 2797),
        ("Runner_Dashboard", 4241),
        ("UpstreamDrift", 14798),
        ("AffineDrift", 5194),
        ("Gasification_Model", 5824),
        ("Gasification_Model", 5735),
        ("Gasification_Model", 5898),
        ("Gasification_Model", 5899),
        ("UpstreamDrift", 15172),
        ("UpstreamDrift", 10333),
        ("Gasification_Model", 10333),
        # armd.py static HOLD set (box parity).
        ("Tools_Private", 2191),
        ("Tools_Private", 2195),
        ("Runner_Dashboard", 4253),
        ("AffineDrift", 5562),
    }
)
DEFAULT_REPOS = (
    "Runner_Dashboard",
    "Repository_Management",
    "UpstreamDrift",
    "AffineDrift",
    "Gasification_Model",
    "Tools",
    "Tools_Private",
)
# #4816 AC5: the priority pilot opens on UpstreamDrift only, behind a reversible flag.
DEFAULT_PRIORITY_REPOS = ("UpstreamDrift",)


@dataclass(frozen=True)
class Candidate:
    """Verified inputs; unknown checks, author or holds must never be guessed."""

    repo: str
    pr: int
    head_sha: str
    author_provider: str = ""
    author_login: str = ""
    title: str = ""
    labels: tuple[str, ...] = ()
    state: str = "OPEN"
    draft: bool = False
    mergeable: str = "MERGEABLE"
    merge_state: str = "CLEAN"
    checks_green: bool = False
    checks_head: str = ""
    holds_available: bool = False
    held: bool = False
    armed: bool = False
    in_merge_queue: bool = False
    blocked: bool = False
    approved: bool = False
    queued: bool = False
    reviewed: bool = False
    prior_runs: int = 0
    providers: tuple[str, ...] = ("codex", "claude")
    # #4816 base/dependency evidence, read-only over the existing snapshot fields.
    head_ref: str = ""
    base_ref: str = ""
    ready_since: str = ""  # ISO-8601 UTC lower bound for when this head became clean-ready

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", self.repo) or ".." in self.repo:
            raise ValueError("repo must be a repository name")
        if type(self.pr) is not int or self.pr < 1 or not re.fullmatch(r"[0-9a-f]{40}", self.head_sha):
            raise ValueError("a candidate needs a positive PR and full lowercase SHA")
        if type(self.prior_runs) is not int or self.prior_runs < 0:
            raise ValueError("prior_runs must be a nonnegative integer")


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    provider: str = ""


def _shepherd_base_candidate(c: Candidate) -> PRCandidate:
    """Map review-arm verified state into merge-shepherd inputs (#4573)."""
    review_passes: tuple[HeadReviewPass, ...] = ()
    if c.checks_green and c.checks_head == c.head_sha:
        review_passes = (
            HeadReviewPass(
                pr=c.pr,
                head_sha=c.head_sha,
                verdict="approve",
                recorded_at=datetime.now(UTC).isoformat(),
            ),
        )
    return PRCandidate(
        c.repo,
        c.pr,
        title=c.title,
        state=c.state,
        is_draft=c.draft,
        mergeable=c.mergeable,
        checks_status="SUCCESS",
        labels=c.labels,
        head_sha=c.head_sha,
        review_passes=review_passes,
        review_decision="APPROVED" if c.approved else "",
        file_paths=(".",),
    )


def decide(c: Candidate, held_prs: frozenset[tuple[str, int]] = HELD_PRS) -> Decision:
    """Arm iff exact-head approval, confirmed checks, no hold and open/non-draft.

    The caller must re-evaluate immediately before arming and pin the mutation
    to this full SHA. All candidates pass the existing shepherd's base policy.
    """
    reason = ""
    if not c.holds_available:
        reason = "holds_unavailable"
    elif c.held:
        reason = "held_pr"
    elif hold := is_held(c.repo, c.pr, c.labels, c.title, held_prs):
        reason = hold
    elif c.armed:
        reason = "already_armed"
    elif c.in_merge_queue:
        reason = "already_queued"
    elif c.blocked:
        reason = "blocked_head"
    elif c.checks_head != c.head_sha:
        reason = "checks_not_at_head"
    elif not c.checks_green:
        reason = "required_checks_not_green"
    elif c.merge_state not in {"CLEAN", "UNSTABLE", "HAS_HOOKS"}:
        reason = "merge_state"
    if reason:
        return Decision("skip", reason)
    base = evaluate_pr_shepherd_eligibility(_shepherd_base_candidate(c))
    if base.action != ShepherdAction.AUTO_ARM:
        return Decision("skip", str(base.reason))
    if c.approved:
        return Decision("arm", "exact_head_approval")
    if c.queued or c.reviewed:
        return Decision("skip", "already_reviewed_or_queued")
    if c.prior_runs >= 4:
        return Decision("escalate", "round_cap")
    if c.author_provider not in PROVIDER_FAMILY:
        return Decision("escalate", "unknown_author")
    author_family = PROVIDER_FAMILY[c.author_provider]
    # A Qwen lane holds the Codex App credential, so its head commit is minted by
    # d-sorgcodexagent[bot]. The reviewer role forbids reviewing a diff its own provider
    # wrote, so offering Codex here spends a round on a guaranteed escalation.
    minted_by = _login_provider(c.author_login)
    for provider in c.providers:
        if provider not in {"codex", "claude"} or PROVIDER_FAMILY[provider] == author_family:
            continue
        if provider == minted_by:
            continue
        return Decision("review", "independent_reviewer", provider)
    return Decision("escalate", "no_independent_reviewer")


@dataclass(frozen=True)
class LiveHead:
    """GitHub PR state read immediately before an arm decision."""

    head_sha: str
    state: str
    draft: bool
    labels: tuple[str, ...] = ()
    title: str = ""


def is_held(repo: str, pr: int, labels: tuple[str, ...], title: str, holds: frozenset[tuple[str, int]]) -> str:
    """The hold reason (``held_pr`` / ``hold_label``) or ``""``."""
    if (repo, pr) in (HELD_PRS | holds):
        return "held_pr"
    if any(label.strip().casefold() in HOLD_LABELS for label in labels):
        return "hold_label"
    if "sidekick" in title.casefold() and "packag" in title.casefold():
        return "hold_label"
    return ""


def arm_gate(
    repo: str,
    pr: int,
    verdict_head: str,
    live: LiveHead,
    *,
    holds: frozenset[tuple[str, int]],
    blocked: bool,
) -> Decision:
    """armd.py parity for an exact-head approve: arm, skip, or requeue a moved head.

    Pre: the verdict at ``verdict_head`` is an effective approve and ``blocked``
    is the ledger state at ``live.head_sha`` (overrides already applied).
    Post: ``arm`` only for an open, non-draft, unheld, unblocked PR whose live
    head equals ``verdict_head``; the arm capability must still pin that SHA.
    """
    Candidate(repo, pr, verdict_head)
    hold = is_held(repo, pr, live.labels, live.title, holds)
    if hold:
        return Decision("skip", hold)
    if live.state != "OPEN":
        return Decision("skip", "not_open")
    if live.draft:
        return Decision("skip", "draft")
    if blocked:
        return Decision("skip", "blocked_head")
    if live.head_sha != verdict_head:
        return Decision("requeue", "head_moved")
    return Decision("arm", "exact_head_approval")


# ── #4816 review-admission priority (stage a; merge queue itself stays FIFO) ──

MIN_DOWNSTREAM_READY = 3
MIN_TRACKS = 2
PILOT_SECONDS = 7 * 24 * 3600  # AC5: the rule self-expires with the pilot window
OWNER_SLOT_TTL_SECONDS = 24 * 3600  # AC4: owner slots expire automatically
QUOTA_ORDINARY_GAP = 3  # AC2: at most one priority in every four dispatches
CLAMP_FACTOR = 2.0  # AC3: priority yields while an ordinary PR waits > 2x the median
CLAMP_MIN_SAMPLES = 3
WAITS_WINDOW = 20


def _otherwise_ready(d: Candidate) -> bool:
    """Downstream evidence counts only open, unheld, non-draft, unarmed PRs."""
    flags = (d.state == "OPEN", not d.draft, d.holds_available, not d.held, not d.armed, not d.in_merge_queue)
    return all(flags) and is_held(d.repo, d.pr, d.labels, d.title, frozenset()) == ""


def _track(d: Candidate) -> str:
    """Author login when the snapshot carries one, else the lane prefix (AC4 tracks)."""
    return d.author_login.strip().casefold() or d.head_ref.split("/", 1)[0].strip().casefold() or "unknown"


def _sole_open_prerequisite(d: Candidate, by_head: dict[tuple[str, str], Candidate]) -> Candidate | None:
    """The one open PR beneath ``d`` in its base chain, else None (unverified fails closed)."""
    if not d.base_ref:
        return None
    ref: str | None = d.base_ref
    first: Candidate | None = None
    seen: set[str] = {d.head_ref}
    while ref and (open_pr := by_head.get((d.repo, ref))) is not None:
        if open_pr.head_ref in seen or first is not None:
            return None
        first = open_pr
        seen.add(open_pr.head_ref)
        ref = open_pr.base_ref
    return first


def bottleneck_prs(candidates: Sequence[Candidate]) -> frozenset[tuple[str, int]]:
    """Verified sole-remaining-prerequisite bottlenecks from existing base refs (AC4).

    Qualifies when >= ``MIN_DOWNSTREAM_READY`` otherwise-ready open PRs have it as
    their only unmerged prerequisite, from >= ``MIN_TRACKS`` distinct identities.
    """
    by_head = {(c.repo, c.head_ref): c for c in candidates if c.head_ref and c.state == "OPEN"}
    graph: dict[tuple[str, int], tuple[set[int], set[str]]] = {}
    for d in candidates:
        b = _sole_open_prerequisite(d, by_head) if _otherwise_ready(d) else None
        if b is None:
            continue
        downs, tracks = graph.setdefault((b.repo, b.pr), (set(), set()))
        downs.add(d.pr)
        tracks.add(_track(d))
    # Author titles and self-declarations are never evidence for this predicate.
    return frozenset(k for k, (d, t) in graph.items() if len(d) >= MIN_DOWNSTREAM_READY and len(t) >= MIN_TRACKS)


@dataclass(frozen=True)
class OwnerSlot:
    """The single runtime owner-priority slot of one repo (#4816 AC4)."""

    repo: str
    pr: int
    set_by: str
    at: datetime

    def __post_init__(self) -> None:
        Candidate(self.repo, self.pr, "0" * 40)
        if not self.set_by.strip():
            raise ValueError("an owner slot must name who set it")

    def live(self, now: datetime) -> bool:
        return now - self.at < timedelta(seconds=OWNER_SLOT_TTL_SECONDS)

    def expires_at(self) -> datetime:
        return self.at + timedelta(seconds=OWNER_SLOT_TTL_SECONDS)


class AdmissionRuntime:
    """Runtime-only state for the #4816 bottleneck review-admission pilot.

    Clean-ready stamps (AC1), per-repo 1-in-4 quota (AC2), 2x aging clamp (AC3),
    owner slots (AC4) and the reversible 7-day UpstreamDrift pilot (AC5). Nothing
    reaches GitHub or the ledger; unproven qualification never wins a slot.
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        repos: Sequence[str] = DEFAULT_PRIORITY_REPOS,
        started: datetime | None = None,
    ) -> None:
        repos = tuple(repos)
        if enabled and not repos:
            raise ValueError("an enabled priority pilot needs at least one repo")
        for repo in repos:
            Candidate(repo, 1, "0" * 40)
        self._enabled = enabled
        self._repos = frozenset(repos)
        self._started = started or datetime.now(UTC)
        self._clean_ready: dict[tuple[str, int], datetime] = {}
        self._waits: dict[str, deque[float]] = {}
        self._since_priority: dict[str, int] = {}
        self._last_priority: dict[str, bool] = {}
        self._owner_slots: dict[str, OwnerSlot] = {}
        self._dispatched = {"priority": 0, "ordinary": 0}

    def pilot_active(self, now: datetime) -> bool:
        return self._enabled and (now - self._started).total_seconds() < PILOT_SECONDS

    # ── owner slots (AC4) ──
    def set_owner_slot(self, repo: str, pr: int, *, set_by: str, now: datetime) -> OwnerSlot:
        slot = OwnerSlot(repo, pr, set_by, now)
        self._owner_slots[repo] = slot  # one slot per repo: the newest set wins
        return slot

    def owner_slot(self, repo: str, now: datetime) -> OwnerSlot | None:
        slot = self._owner_slots.get(repo)
        if slot is None:
            return None
        if not slot.live(now):
            del self._owner_slots[repo]  # auto-expire on read (AC4)
            return None
        return slot

    def clean_ready(self, c: Candidate, now: datetime) -> datetime:
        """Earliest known clean-ready time (AC1): the candidate hint or the observation
        time; once stamped, only an earlier one replaces it, so order cannot be reset.
        """
        stamp = now
        if c.ready_since:
            try:
                parsed = datetime.fromisoformat(c.ready_since)
            except ValueError:
                parsed = None
            if parsed is not None:
                stamp = parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        key = (c.repo, c.pr)
        seen = self._clean_ready.get(key)
        if seen is None or stamp < seen:
            self._clean_ready[key] = stamp
        return self._clean_ready[key]

    def waited(self, c: Candidate, now: datetime) -> float:
        return max(0.0, (now - self.clean_ready(c, now)).total_seconds())

    def qualifies(self, c: Candidate, bottlenecks: frozenset[tuple[str, int]], now: datetime) -> bool:
        if not self.pilot_active(now) or c.repo not in self._repos:
            return False
        if (c.repo, c.pr) in bottlenecks:
            return True
        slot = self.owner_slot(c.repo, now)
        return slot is not None and slot.pr == c.pr

    def median_wait(self, repo: str) -> float | None:
        waits = self._waits.get(repo)
        if waits is None or len(waits) < CLAMP_MIN_SAMPLES:
            return None
        return statistics.median(waits)

    def record_dispatch(self, repo: str, *, priority: bool, waited_seconds: float | None, now: datetime) -> None:
        """Commit one real review dispatch to the per-repo quota window; dry-run never calls it."""
        if waited_seconds is not None:
            self._waits.setdefault(repo, deque(maxlen=WAITS_WINDOW)).append(max(0.0, float(waited_seconds)))
        self._since_priority[repo] = 0 if priority else self._since_priority.get(repo, 0) + 1
        self._last_priority[repo] = priority
        self._dispatched["priority" if priority else "ordinary"] += 1

    def _priority_ok(self, repo: str, *, since: int, last: bool, oldest_ordinary_wait: float) -> bool:
        if last or since < QUOTA_ORDINARY_GAP:
            return False  # AC2: never two in a row, and at most one of every four
        med = self.median_wait(repo)
        return not (med is not None and oldest_ordinary_wait > CLAMP_FACTOR * med)  # AC3

    def plan(
        self, reviews: Sequence[Candidate], bottlenecks: frozenset[tuple[str, int]], now: datetime
    ) -> list[tuple[Candidate, bool]]:
        """Per-repo order: oldest-CLEAN-first baseline (AC1), then quota-bound priority.

        Every review candidate appears once with its priority flag; repo blocks keep
        the intake order. Only simulated counters move here (real state advances on
        :meth:`record_dispatch`); a qualifying PR yields to the 1-in-4 window (AC2)
        and to any ordinary PR aging past the clamp until that one dispatches (AC3).
        """
        ordered: list[tuple[Candidate, bool]] = []
        for repo in dict.fromkeys(c.repo for c in reviews):
            group = sorted(
                (c for c in reviews if c.repo == repo),
                key=lambda c: (self.clean_ready(c, now), c.pr),
            )
            qual = [c for c in group if self.qualifies(c, bottlenecks, now)]
            qual_keys = {(c.repo, c.pr) for c in qual}
            ordinary = [c for c in group if (c.repo, c.pr) not in qual_keys]
            since, last = self._since_priority.get(repo, 0), self._last_priority.get(repo, False)
            while qual or ordinary:
                ok = bool(qual)
                if ok and ordinary:
                    ok = self._priority_ok(
                        repo, since=since, last=last, oldest_ordinary_wait=self.waited(ordinary[0], now)
                    )
                if ok:
                    ordered.append((qual.pop(0), True))
                    since, last = 0, True
                else:
                    ordered.append((ordinary.pop(0), False))
                    since, last = since + 1, False
        return ordered

    def snapshot(self, now: datetime) -> dict[str, object]:
        """Bounded runtime-only view for the review-arm status (AC5 kill metrics)."""
        return {
            "pilot_active": self.pilot_active(now),
            "repos": sorted(self._repos),
            "dispatched": dict(self._dispatched),
            "per_repo": {
                repo: {
                    "since_priority": self._since_priority.get(repo, 0),
                    "last_priority": self._last_priority.get(repo, False),
                    "median_wait_seconds": self.median_wait(repo),
                }
                for repo in sorted(self._repos)
            },
            "owner_slots": {
                repo: {"pr": s.pr, "set_by": s.set_by, "expires_at": s.expires_at().isoformat()}
                for repo, s in list(self._owner_slots.items())
                if s.live(now)
            },
        }
