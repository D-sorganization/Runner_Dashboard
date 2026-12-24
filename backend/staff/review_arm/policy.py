"""Pure intake and arm preconditions for #4249; no GitHub mutations."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from coordination.merge_shepherd import HOLD_LABELS, PRCandidate, ShepherdAction, evaluate_pr_shepherd_eligibility
from coordination.merge_shepherd_exact_head import HeadReviewPass, _login_provider, head_sha_matches
from coordination.merge_shepherd_family_quorum import family_quorum_at_head
from head_sha import FULL_SHA_CHARS, is_canonical_head_sha
from staff.review import PROVIDER_FAMILY

if TYPE_CHECKING:
    from staff.review_arm.playbook import PlaybookConfig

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
    review_decision: str = ""
    checks_green: bool = False
    checks_head: str = ""
    holds_available: bool = False
    held: bool = False
    armed: bool = False
    in_merge_queue: bool = False
    blocked: bool = False
    approved: bool = False
    #: The ledger approved this head, but the approve is past the armer's PASS TTL (#4807).
    approval_expired: bool = False
    queued: bool = False
    reviewed: bool = False
    prior_runs: int = 0
    providers: tuple[str, ...] = ("codex", "claude")
    #: Playbook inputs (#4888); empty paths fail closed to the high-risk tier.
    author_model: str = ""
    file_paths: tuple[str, ...] = ()
    files_complete: bool = True
    #: Exact-head review rows, so the two-family quorum can replay #5100 at this head.
    review_passes: tuple[HeadReviewPass, ...] = ()

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", self.repo) or ".." in self.repo:
            raise ValueError("repo must be a repository name")
        if (
            type(self.pr) is not int
            or self.pr < 1
            or not is_canonical_head_sha(self.head_sha, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS)
        ):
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

    A head GitHub blocks behind a changes-requested verdict escalates instead:
    the loop can neither arm it nor clear the block, and an auto-merge already
    enabled on that head is not progress — it can never fire while the block
    stands. The caller must re-evaluate immediately before arming and pin the
    mutation to this full SHA. All candidates pass the existing shepherd's
    base policy.
    """
    stale_changes = c.merge_state == "BLOCKED" and c.review_decision == "CHANGES_REQUESTED"
    reason = ""
    if not c.holds_available:
        reason = "holds_unavailable"
    elif c.held:
        reason = "held_pr"
    elif hold := is_held(c.repo, c.pr, c.labels, c.title, held_prs):
        reason = hold
    elif c.armed and not stale_changes:
        reason = "already_armed"
    elif c.in_merge_queue:
        reason = "already_queued"
    elif c.blocked:
        reason = "blocked_head"
    elif c.checks_head != c.head_sha:
        reason = "checks_not_at_head"
    elif not c.checks_green:
        reason = "required_checks_not_green"
    elif stale_changes:
        reason = "stale_changes_requested"
    elif c.merge_state not in {"CLEAN", "UNSTABLE", "HAS_HOOKS"}:
        reason = "merge_state"
    if reason == "stale_changes_requested":
        # Only a fresh review from the blocking reviewer login or a maintainer dismissal lifts
        # GitHub's changes-requested block, so a dispatched read-only round cannot clear it;
        # the owner must commission one (#4773 — previously this state was skipped blind,
        # and an enabled auto-merge hid it behind already_armed).
        return Decision("escalate", reason)
    if reason:
        return Decision("skip", reason)
    base = evaluate_pr_shepherd_eligibility(_shepherd_base_candidate(c))
    if base.action != ShepherdAction.AUTO_ARM:
        return Decision("skip", str(base.reason))
    if c.approved:
        return Decision("arm", "exact_head_approval")
    if c.approval_expired:
        # The armer refuses an approve past its TTL, so deciding "arm" here would loop on
        # refusals every scan; escalate once (deduplicated per head and reason) instead.
        return Decision("escalate", "exact_head_approval_expired")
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


@dataclass
class ReviewArmPolicy:
    """Risk-tiered wrapper over :func:`decide` (#4888).

    With the playbook disabled (the shipped config), or after a Bayesian
    auto-revert, it is exactly the legacy policy. With it enabled and the #4897
    receipt valid, a high-risk head must pass the exact-head two-family quorum
    (#4251/#5100) before an arm decision stands.
    """

    playbook: PlaybookConfig | None = None
    held_prs: frozenset[tuple[str, int]] = HELD_PRS

    def decide(
        self,
        c: Candidate,
        playbook: PlaybookConfig | None = None,
        sequential_state: Any = None,
    ) -> Decision:
        cfg = playbook if playbook is not None else self.playbook
        base = decide(c, self.held_prs)
        if cfg is None or not cfg.enabled:
            return base
        if sequential_state is not None and getattr(sequential_state, "auto_reverted", False):
            return base
        from staff.review_arm.playbook import classify_risk, validate_playbook_activation  # noqa: PLC0415

        validate_playbook_activation(cfg)
        risk = classify_risk(cfg, c.repo, c.file_paths or None, c.labels, files_complete=c.files_complete)
        if risk.required_families < 2 or base.action != "arm":
            return base
        known_shas = tuple({row.head_sha for row in c.review_passes if row.pr == c.pr} | {c.head_sha})
        at_head = tuple(
            row
            for row in c.review_passes
            if row.pr == c.pr and head_sha_matches(row.head_sha, c.head_sha, known_shas=known_shas)
        )
        if c.review_passes and not at_head:
            return Decision("skip", "stale_head_approval")
        ok, reason = family_quorum_at_head(
            c.review_passes,
            pr=c.pr,
            head_sha=c.head_sha,
            author_provider=c.author_provider,
            quorum=risk.required_families,
            author_model=c.author_model,
            author_login=c.author_login,
        )
        if not ok:
            return Decision("skip", reason)
        return base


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
