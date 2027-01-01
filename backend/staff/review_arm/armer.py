"""Arm-only GitHub capability for review-arm (automerge_guard semantics, Refs #4249).

The only mutation this module can send is ``enablePullRequestAutoMerge`` with
``expectedHeadOid`` pinned to the reviewed head. There is no merge, enqueue,
admin or REST-merge path, and no fallback to one: a refused arm is reported.
Before arming it re-reads the PR and refuses a moved head, a closed or draft
PR, a hold label or held PR, incomplete label data, unacknowledged file
deletions (RD #4449: the guard's ``deletions-acknowledged`` label/body rule) and
a head that still carries an unresolved FIX-NEEDED or BLOCKED verdict, from its
issue comments or its formal GitHub reviews, at the head (#4778, #4782). Every
caller must supply ``review_passes``, and the head must carry a fresh approve in
that list before any arm is attempted; there is no bypass (#4704, #4807).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from staff.review_arm.policy import Candidate, LiveHead, is_held

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from coordination.merge_shepherd import latest_bot_ejection, same_head_bot_ejection_stop  # noqa: E402
from coordination.merge_shepherd_exact_head import HeadReviewPass, pass_at_head  # noqa: E402

from scripts import automerge_guard  # noqa: E402

log = logging.getLogger(__name__)

ORG = "D-sorganization"
MAX_FILE_PAGES = 30  # 3000 files; a larger diff is refused rather than partly checked
MAX_COMMIT_PAGES = 3  # GitHub lists at most 250 PR commits; a list that long is refused as partial
MAX_COMMENT_PAGES = 10  # 1000 comments; a PR with more has no trustworthy veto history
MAX_REVIEW_PAGES = 10  # 1000 formal reviews; same refusal polarity as the comment history

PR_QUERY = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      id number headRefOid state isDraft title body
      labels(first: 100) { pageInfo { hasNextPage } nodes { name } }
      autoMergeRequest { enabledAt }
      commits(last: 1) { nodes { commit { oid committedDate } } }
      timelineItems(last: 20, itemTypes: [REMOVED_FROM_MERGE_QUEUE_EVENT]) {
        nodes {
          ... on RemovedFromMergeQueueEvent { createdAt reason actor { login } }
        }
      }
    }
  }
}"""

ARM_MUTATION = """mutation($id: ID!, $oid: GitObjectID!) {
  enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $oid}) {
    pullRequest { headRefOid autoMergeRequest { enabledAt mergeMethod } }
  }
}"""

#: Model tokens the run ledger writes when it does not know who reviewed (#5336).
UNNAMED_MODELS = frozenset({"", "unknown", "none", "null", "n/a"})

GraphQL = Callable[[str, dict[str, Any]], Mapping[str, Any]]
RestGet = Callable[[str], Any]


@dataclass(frozen=True)
class ArmOutcome:
    armed: bool
    detail: str


class GitHubArmer:
    """``graphql`` returns the response ``data``; ``rest_get`` performs GET only."""

    def __init__(self, *, graphql: GraphQL, rest_get: RestGet, owner: str = ORG) -> None:
        self._graphql = graphql
        self._rest_get = rest_get
        self._owner = owner

    def _read(self, repo: str, pr: int) -> Mapping[str, Any]:
        data = self._graphql(PR_QUERY, {"owner": self._owner, "name": repo, "number": pr})
        node = (data.get("repository") or {}).get("pullRequest")
        if not isinstance(node, Mapping):
            raise OSError(f"{repo}#{pr} could not be read")
        return node

    @staticmethod
    def _labels(node: Mapping[str, Any]) -> tuple[str, ...] | None:
        labels = node.get("labels") or {}
        if (labels.get("pageInfo") or {}).get("hasNextPage", True):
            return None
        return tuple(str(row["name"]) for row in labels.get("nodes") or [])

    def live(self, repo: str, pr: int) -> LiveHead:
        """Current PR state; incomplete label data raises (holds unknown)."""
        node = self._read(repo, pr)
        labels = self._labels(node)
        if labels is None:
            raise OSError(f"{repo}#{pr} labels incomplete; holds unknown")
        return LiveHead(
            head_sha=str(node.get("headRefOid") or ""),
            state=str(node.get("state") or ""),
            draft=bool(node.get("isDraft", True)),
            labels=labels,
            title=str(node.get("title") or ""),
        )

    def _files(self, repo: str, pr: int) -> list[Mapping[str, Any]] | None:
        """Every changed-file row, or ``None`` if the list is unreadable or truncated."""
        rows_out: list[Mapping[str, Any]] = []
        for page in range(1, MAX_FILE_PAGES + 1):
            rows = self._rest_get(f"/repos/{self._owner}/{repo}/pulls/{pr}/files?per_page=100&page={page}")
            if not isinstance(rows, list):
                return None
            rows_out += [r for r in rows if isinstance(r, Mapping)]
            if len(rows) < 100:
                return rows_out
        return None

    def file_paths(self, repo: str, pr: int) -> tuple[str, ...] | None:
        """Changed file paths at the current head, or ``None`` when unavailable.

        Observation only (playbook shadow): a partial or unreadable list stays
        ``None`` so the caller fails closed instead of judging a truncated diff.
        """
        rows = self._files(repo, pr)
        if rows is None:
            return None
        return tuple(str(r["filename"]) for r in rows if r.get("filename"))

    def _commits(self, repo: str, pr: int) -> list[Mapping[str, Any]] | None:
        """Every commit row on the PR, or ``None`` when unreadable or truncated (#5336).

        An empty first page or a non-mapping row is unreadable, never an empty
        contributor set: dropping such rows armed over an unknown history (#5337).
        """
        rows_out: list[Mapping[str, Any]] = []
        for page in range(1, MAX_COMMIT_PAGES + 1):
            rows = self._rest_get(f"/repos/{self._owner}/{repo}/pulls/{pr}/commits?per_page=100&page={page}")
            if not isinstance(rows, list) or not (rows or rows_out):
                return None
            if not all(isinstance(row, Mapping) for row in rows):
                return None
            rows_out += rows
            if len(rows) < 100:
                return rows_out
        return None

    def _contributor_refusal(self, repo: str, pr: int, head: str, review_passes: Sequence[HeadReviewPass]) -> str:
        """Why the governing exact-head PASS came from a PR contributor, or ``""`` (#5336).

        Pre: ``review_passes`` already satisfied :func:`pass_at_head` at ``head``.
        The hub ledger records a PASS without re-reading who wrote the PR, and the
        guard's ``author_model`` resolves one lane per PR, so an earlier lane
        disappears once a later commit declares another model. Judging the governing
        pass against every non-merge commit's own author and declared model closes
        that route. The pass is judged by its App login, its model and its executing
        provider. Post: an unreadable or truncated commit history, or a pass naming no
        model, fleet reviewer App or known provider, is a refusal, never a silent pass.
        """
        from coordination.merge_shepherd_exact_head import governing_pass_at_head  # noqa: PLC0415

        from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
            IndependentHeadReview,
            author_provider_family,
            contributors_from_commits,
            normalize_model_token,
            reviewer_login_family,
            reviewer_matches_contributor,
        )

        row, _detail = governing_pass_at_head(review_passes, pr=pr, head_sha=head)
        if row is None:
            return ""
        provider_known = bool(author_provider_family(row.reviewer_provider))
        if (
            normalize_model_token(row.reviewer_model) in UNNAMED_MODELS
            and not reviewer_login_family(row.reviewer_login)
            and not provider_known
        ):
            return f"exact-head PASS@{head[:8]}: the reviewer could not be identified; not armed (#5336)"
        commits = self._commits(repo, pr)
        if commits is None:
            return "PR contributor history is unreadable; not armed (#5336)"
        try:
            contributors = contributors_from_commits(commits, head_sha=head)
        except ValueError as exc:
            return f"PR contributor history is unreadable ({exc}); not armed (#5336)"
        from shared_scripts.approval_head_freshness import commit_facts, pre_head_approval_reason  # noqa: PLC0415

        pre_head = pre_head_approval_reason(commit_facts(commits), head, row.recorded_at)
        if pre_head:
            return pre_head
        reviewer = IndependentHeadReview(
            verdict=row.verdict,
            head_sha=row.head_sha,
            reviewer_model=row.reviewer_model,
            created_at=row.recorded_at,
            reviewer_login=row.reviewer_login,
        )
        identities = [reviewer]
        if provider_known:
            # The shared row has no provider field, so the provider is judged as a second identity.
            identities.append(replace(reviewer, reviewer_model=row.reviewer_provider))
        for contributor in contributors:
            if any(reviewer_matches_contributor(identity, contributor) for identity in identities):
                lane = contributor.login or contributor.model
                return (
                    f"exact-head PASS@{head[:8]} came from a contributor lane ({lane}); "
                    "a contributor's PASS is not independent (#5336)"
                )
        return ""

    def _removed_files(self, repo: str, pr: int) -> list[str] | None:
        rows = self._files(repo, pr)
        if rows is None:
            return None
        return [str(r.get("filename")) for r in rows if r.get("status") == "removed"]

    def _queue_ejection_refusal(self, repo: str, pr: int, head: str, node: Mapping[str, Any]) -> str:
        """Why this unchanged head may not re-enter the queue that ejected it, or ``""``.

        Pre: ``node`` was read by :data:`PR_QUERY`, so it carries ``commits`` and the
        removal ``timelineItems``. A ``github-merge-queue`` ejection of this head is
        normally the queue's own verdict on the head, and re-arming repeats it (#5012).
        Post: a detected bot ejection of the unchanged head is recorded in the shared
        ``arm-refusals.json`` ledger when one is configured, so every armer and the
        shepherd agree even when one of them cannot read the live timeline. A ledger
        row for exactly this head blocks the arm as well. No comments are fetched
        here, so an owner retry authorisation recorded there is not consulted — this
        path fails closed, and the retry is left to the shepherd pass.
        """
        commits = (node.get("commits") or {}).get("nodes") or []
        last = commits[-1] if commits and isinstance(commits[-1], Mapping) else {}
        head_at = str((last.get("commit") or {}).get("committedDate") or "")
        events = (node.get("timelineItems") or {}).get("nodes") or []
        ejection = latest_bot_ejection(events, head_committed_at=head_at)
        if ejection is not None:
            automerge_guard.record_queue_ejection(
                repo,
                pr,
                head_sha=head,
                ejected_at=str(ejection["createdAt"]),
                reason=str(ejection["reason"]),
            )
        return same_head_bot_ejection_stop(
            events, (), head_committed_at=head_at
        ) or automerge_guard.ledger_refusal_reason(repo, pr, head)

    def _standing_veto(self, repo: str, pr: int, head: str) -> str:
        """Why this head may not be armed over a reviewer's objection, or ``""``.

        Review-arm only saw objections from runs it dispatched itself; a FIX-NEEDED recorded
        elsewhere on GitHub was invisible here, which is how UD#16059 was armed hours after its
        objection (#4778). Issue comments alone were not enough either: the verdict publisher
        also submits the objection as a formal REQUEST_CHANGES review, which lives only on the
        Reviews API (#4782). Incomplete history is a refusal, never a silent pass.
        """
        from shared_scripts.independent_exact_head_review import (  # noqa: PLC0415
            parse_github_reviews,
            parse_issue_comments,
            unresolved_veto_at_head,
        )

        comments: list[Any] = []
        reviews: list[Any] = []
        try:
            surfaces = (
                (f"/repos/{self._owner}/{repo}/issues/{pr}/comments", comments, MAX_COMMENT_PAGES),
                (f"/repos/{self._owner}/{repo}/pulls/{pr}/reviews", reviews, MAX_REVIEW_PAGES),
            )
            for path, sink, cap in surfaces:
                for page in range(1, cap + 1):
                    rows = self._rest_get(f"{path}?per_page=100&page={page}")
                    if not isinstance(rows, list):
                        return "reviewer verdict history is unreadable; not armed"
                    sink += [r for r in rows if isinstance(r, Mapping)]
                    if len(rows) < 100:
                        break
                else:
                    return "reviewer verdict history is incomplete; not armed"
            veto = unresolved_veto_at_head(
                [
                    *parse_issue_comments(comments, pr_number=pr, head_sha=head),
                    *parse_github_reviews(reviews, head_sha=head),
                ],
                head_sha=head,
            )
            if veto is None:
                return ""
            return (
                f"unresolved exact-head {veto.verdict}@{veto.head_sha[:8]} from "
                f"{veto.reviewer_model or 'an unnamed reviewer'} still stands at this head; "
                "a later PASS does not retire it (#4778)"
            )
        except Exception as exc:  # noqa: BLE001 — an unreadable history never authorises an arm
            return f"reviewer verdict history unavailable; not armed: {exc}"[:300]

    def arm(
        self,
        repo: str,
        pr: int,
        head: str,
        *,
        holds: frozenset[tuple[str, int]],
        review_passes: Sequence[HeadReviewPass],
    ) -> ArmOutcome:
        """Arm squash auto-merge on ``repo#pr`` pinned to ``head``, or explain the refusal.

        Pre: ``head`` is the full SHA an effective approve was recorded at.
        Pre: ``review_passes`` must contain a fresh independent approve at exactly
        ``head``; the armer verifies that itself instead of trusting the caller's gate
        (#4704). The argument is required and ``None`` or an empty list is refused as
        ``no_exact_head_pass``, so no call site can arm without exact-head evidence (#4807).
        Post: at most one ``enablePullRequestAutoMerge``; ``armed`` is True only if
        GitHub reports auto-merge enabled at ``head`` (or it already was).
        """
        Candidate(repo, pr, head)
        node = self._read(repo, pr)
        labels = self._labels(node)
        refusal = ""
        if labels is None:
            refusal = "labels incomplete; holds unknown"
        elif hold := is_held(repo, pr, labels, str(node.get("title") or ""), holds):
            refusal = hold
        elif node.get("state") != "OPEN":
            refusal = f"not open ({node.get('state')})"
        elif node.get("isDraft", True):
            refusal = "draft"
        elif node.get("headRefOid") != head:
            refusal = f"head moved (reviewed {head[:8]}, now {str(node.get('headRefOid'))[:8]})"
        elif review_passes is None or not pass_at_head(review_passes, pr=pr, head_sha=head)[0]:
            refusal = "no_exact_head_pass"
        elif node.get("autoMergeRequest"):
            return ArmOutcome(True, "already armed")
        if refusal:
            return ArmOutcome(False, refusal)
        veto = self._standing_veto(repo, pr, head)
        if veto:
            return ArmOutcome(False, veto)
        contributor_stop = self._contributor_refusal(repo, pr, head, review_passes)
        if contributor_stop:
            return ArmOutcome(False, contributor_stop)
        ejection_stop = self._queue_ejection_refusal(repo, pr, head, node)
        if ejection_stop:
            return ArmOutcome(False, ejection_stop)
        removed = self._removed_files(repo, pr)
        lowered = {label.strip().lower() for label in labels or ()}
        if removed is None:
            return ArmOutcome(False, "changed-file list unavailable; deletions unknown")
        if removed and not automerge_guard._deletions_acknowledged(lowered, str(node.get("body") or "")):
            shown = ", ".join(removed[:5])
            return ArmOutcome(False, f"diff deletes {len(removed)} tracked file(s) with no acknowledgement: {shown}")
        try:
            data = self._graphql(ARM_MUTATION, {"id": str(node["id"]), "oid": head})
        except Exception as exc:  # noqa: BLE001 — a refused arm is reported, never retried or merged
            log.warning("review-arm: arm refused on %s#%s: %s", repo, pr, exc)
            return ArmOutcome(False, f"arm refused: {exc}"[:300])
        result = ((data.get("enablePullRequestAutoMerge") or {}).get("pullRequest")) or {}
        if result.get("headRefOid") != head or not result.get("autoMergeRequest"):
            return ArmOutcome(False, "GitHub did not report auto-merge enabled at the reviewed head")
        log.info("review-arm: auto-merge armed on %s#%s @%s (squash)", repo, pr, head[:8])
        return ArmOutcome(True, "armed")
