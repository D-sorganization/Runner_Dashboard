"""Pre-open duplicate PR check and superseded-twin closure (issue #4966).

One rule, two moments: a repository must not carry two live PRs for the same
closing scope. :func:`find_duplicate_open_prs` answers *before* ``gh pr create``
so a lane never opens the twin; :func:`close_superseded_twins` runs *after* one
twin merges and closes the survivors, citing the merged PR. The fleet
redundant-PR closer remains the only other writer of PR state, and this module
is its merge-triggered half.

DbC:

* Pre (both): ``repo`` is a bare name or ``owner/name``; a check needs an
  ``issue`` or a ``branch``; ``merged_pr`` is positive.
* Pre (closure): the merged PR is readable, has ``merged_at`` and names at least
  one closing issue — without proven closing evidence no sibling is superseded.
* Post: a PR is closed only when its author is a bot, its base equals the merged
  PR's base, and its closing-issue set is a non-empty subset of the merged PR's.
  Drafts count as twins; a human PR never is. ``dry_run`` mutates nothing.
* Reads fail closed: an unreadable GitHub is ``available: false`` on the check
  and :class:`PrEvidenceUnavailable` on the closure, never a false "safe to open".
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from typing import Any

from coordination import gh_cli
from coordination.jobs import bounded_open_pulls_path
from coordination.service import now_iso
from staff.claim_guard import _CLOSING, DEFAULT_ORG, full_repo
from staff.preflight_duplicate_guard import is_issue_referenced_in_pr

log = logging.getLogger("dashboard.coordination.pr_duplicates")

SyncFetch = Callable[[str], Any]

MATCH_BRANCH = "same_branch"
MATCH_CLOSING = "closing_issue"
MATCH_REFERENCE = "issue_reference"
HARD_MATCHES = frozenset({MATCH_BRANCH, MATCH_CLOSING})

#: Same closing keywords GitHub itself honours (``staff.claim_guard._CLOSING``);
#: ``Refs #7`` links a PR but does not close #7, so it is not twin evidence.
_CLOSING_ISSUE_RE = re.compile(rf"\b{_CLOSING}\b[:\s]+(?:[\w.-]+/[\w.-]+)?#(\d+)", re.IGNORECASE)


class PrEvidenceUnavailable(RuntimeError):
    """GitHub could not be read, so no verdict is safe (→ 503)."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message

    def to_detail(self) -> dict[str, Any]:
        return {"error": "pr_evidence_unavailable", "message": self.message}


class TwinClosureError(ValueError):
    """The merge evidence does not license closing twins (→ 422)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def to_detail(self) -> dict[str, Any]:
        return {"error": self.code, "message": self.message}


def closing_issue_numbers(title: str | None, body: str | None) -> frozenset[int]:
    """Issue numbers a PR closes from its title/body (``Refs #7`` is not a close)."""
    text = f"{title or ''}\n{body or ''}"
    return frozenset(int(match) for match in _CLOSING_ISSUE_RE.findall(text)) if text.strip() else frozenset()


def _text(node: Any, field: str) -> str:
    return str(node.get(field) or "") if isinstance(node, Mapping) else ""


def _author_login(pr: Mapping[str, Any]) -> str:
    return _text(pr.get("user"), "login")


def _branch_ref(pr: Mapping[str, Any], side: str) -> str:
    leg = pr.get(side)
    return str(leg.get("ref") or "") if isinstance(leg, Mapping) else ""


def _author_is_bot(pr: Mapping[str, Any]) -> bool:
    user = pr.get("user")
    if not isinstance(user, Mapping):
        return False
    return _text(user, "type").lower() == "bot" or _text(user, "login").endswith("[bot]")


def _twin_row(pr: Mapping[str, Any], *, merged_pr: int, issues: frozenset[int]) -> dict[str, Any]:
    return {
        "pr": pr.get("number"),
        "url": _text(pr, "html_url"),
        "head_ref": _branch_ref(pr, "head"),
        "author": _author_login(pr),
        "closing_issues": sorted(issues),
        "superseded_by": merged_pr,
    }


def _open_pulls(repo_full: str, list_get: SyncFetch) -> list[dict[str, Any]]:
    """Open PRs of ``repo_full``; raises :class:`PrEvidenceUnavailable` when unreadable."""
    try:
        pulls = list_get(bounded_open_pulls_path(repo_full))
    except Exception as exc:  # noqa: BLE001 — any gh failure means no evidence, not "no duplicates"
        raise PrEvidenceUnavailable(f"could not list open PRs in {repo_full}: {exc}") from exc
    if not isinstance(pulls, list):
        raise PrEvidenceUnavailable(f"open PR listing for {repo_full} is not a list")
    return [pr for pr in pulls if isinstance(pr, dict)]


def _match_open_pr(pr: Mapping[str, Any], *, issue: int | None, branch: str | None) -> list[str]:
    matched: list[str] = []
    if branch and _branch_ref(pr, "head") == branch:
        matched.append(MATCH_BRANCH)
    if issue and issue in closing_issue_numbers(_text(pr, "title"), _text(pr, "body")):
        matched.append(MATCH_CLOSING)
    if issue and not matched and is_issue_referenced_in_pr(dict(pr), issue):
        matched.append(MATCH_REFERENCE)
    return matched


def find_duplicate_open_prs(
    repo: str,
    *,
    issue: int | None = None,
    branch: str | None = None,
    fetch: SyncFetch | None = None,
) -> dict[str, Any]:
    """Open PRs that a new PR for ``repo``/``issue``/``branch`` would duplicate.

    Post: ``action`` is ``iterate_existing_pr`` when a hard twin (same branch or
    a closing keyword for ``issue``) exists, ``confirm_before_opening`` when a PR
    only mentions the issue, ``open_pr`` when nothing matches, and ``unknown``
    when GitHub could not be read (``available: false``).
    """
    if not issue and not branch:
        raise ValueError("find_duplicate_open_prs needs an issue or branch to check against")
    repo_full = full_repo(repo)
    get: SyncFetch = fetch or gh_cli.gh_api_json_all
    base = {
        "repo": repo_full.removeprefix(f"{DEFAULT_ORG}/"),
        "issue": issue,
        "branch": branch,
        "generated_at": now_iso(),
    }
    try:
        pulls = _open_pulls(repo_full, get)
    except PrEvidenceUnavailable as exc:
        log.warning("pr duplicates: %s", exc)
        return {**base, "available": False, "duplicate": False, "action": "unknown", "candidates": []}
    candidates: list[dict[str, Any]] = []
    for pr in pulls:
        matched = _match_open_pr(pr, issue=issue, branch=branch)
        if matched:
            candidates.append(
                {
                    "number": pr.get("number"),
                    "url": _text(pr, "html_url"),
                    "head_ref": _branch_ref(pr, "head"),
                    "draft": bool(pr.get("draft")),
                    "created_at": _text(pr, "created_at"),
                    "author": _text(pr.get("user"), "login") if isinstance(pr.get("user"), Mapping) else "",
                    "matched": sorted(matched),
                    "strength": "hard" if HARD_MATCHES.intersection(matched) else "soft",
                }
            )
    candidates.sort(key=lambda row: (row["strength"], int(row["number"] or 0)))
    strengths = {row["strength"] for row in candidates}
    action = "iterate_existing_pr" if "hard" in strengths else ("confirm_before_opening" if candidates else "open_pr")
    return {**base, "available": True, "duplicate": bool(candidates), "action": action, "candidates": candidates}


def _merged_closing_evidence(
    repo_full: str, merged_pr: int, detail_get: SyncFetch
) -> tuple[dict[str, Any], frozenset[int]]:
    """The merged PR payload and its closing issues. Raises ``TwinClosureError`` otherwise."""
    try:
        payload = detail_get(f"/repos/{repo_full}/pulls/{merged_pr}")
    except Exception as exc:  # noqa: BLE001
        raise PrEvidenceUnavailable(f"could not read {repo_full}#{merged_pr}: {exc}") from exc
    if not isinstance(payload, dict) or not payload:
        raise PrEvidenceUnavailable(f"{repo_full}#{merged_pr} returned no pull payload")
    if not payload.get("merged_at"):
        raise TwinClosureError(
            "not_merged", f"PR #{merged_pr} in {repo_full} is not merged; nothing has been superseded yet."
        )
    issues = closing_issue_numbers(_text(payload, "title"), _text(payload, "body"))
    if not issues:
        raise TwinClosureError(
            "no_closing_issue",
            f"Merged PR #{merged_pr} closes no issue, so no sibling PR can be proven superseded by it.",
        )
    return payload, issues


def _twin_disposition(twin: Mapping[str, Any], *, merged_issues: frozenset[int], merged_base: str) -> tuple[str, str]:
    """``("close", reason)`` or ``("skip", reason)`` for one open sibling."""
    issues = closing_issue_numbers(_text(twin, "title"), _text(twin, "body"))
    if not issues.intersection(merged_issues):
        return "skip", "no_shared_issue"
    if not issues.issubset(merged_issues):
        return "skip", "distinct_scope"
    if _branch_ref(twin, "base") != merged_base:
        return "skip", "different_base"
    if not _author_is_bot(twin):
        return "skip", "human_author"
    return "close", "superseded"


def _superseded_comment(merged_pr: int, loser_pr: int, issues: frozenset[int]) -> str:
    issue_list = ", ".join(f"#{number}" for number in sorted(issues))
    return (
        f"Closing #{loser_pr} as superseded — #{merged_pr} merged and already delivers {issue_list} "
        "for this lane. Open a follow-up PR if this branch carries work beyond that scope."
    )


def close_superseded_twins(
    repo: str,
    merged_pr: int,
    *,
    dry_run: bool = True,
    fetch: SyncFetch | None = None,
    close_pr: Callable[[str, int], Any] | None = None,
    comment: Callable[[str, int, str], Any] | None = None,
) -> dict[str, Any]:
    """Close open PRs that the merge of ``merged_pr`` superseded (dry run by default).

    Post: ``closed`` lists only PRs actually closed; ``superseded`` lists every
    twin proven by the merge evidence, so a dry run reports what a live run
    would do. Failures to close one twin are reported per PR, never swallowed.
    """
    if int(merged_pr) <= 0:
        raise ValueError("merged_pr must be a positive PR number")
    repo_full = full_repo(repo)
    detail_get: SyncFetch = fetch or gh_cli.gh_api_json
    list_get: SyncFetch = fetch or gh_cli.gh_api_json_all
    merged, merged_issues = _merged_closing_evidence(repo_full, int(merged_pr), detail_get)
    closer = close_pr or _default_close_pr
    commenter = comment or _default_comment
    superseded: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    closed: list[int] = []
    for twin in _open_pulls(repo_full, list_get):
        number = twin.get("number")
        if not isinstance(number, int) or number == merged_pr:
            continue
        verdict, reason = _twin_disposition(twin, merged_issues=merged_issues, merged_base=_branch_ref(merged, "base"))
        if verdict == "skip":
            skipped.append({"pr": number, "reason": reason})
            continue
        issues = closing_issue_numbers(_text(twin, "title"), _text(twin, "body"))
        superseded.append(_twin_row(twin, merged_pr=merged_pr, issues=issues))
        if dry_run:
            continue
        try:
            closer(repo_full, number)
            commenter(repo_full, number, _superseded_comment(merged_pr, number, merged_issues))
        except Exception as exc:  # noqa: BLE001 — one refusing PR must not abort the sweep
            log.warning("pr duplicates: could not close %s#%s: %s", repo_full, number, exc)
            skipped.append({"pr": number, "reason": "close_failed", "error": str(exc)[:200]})
            continue
        closed.append(number)
    return {
        "repo": repo_full.removeprefix(f"{DEFAULT_ORG}/"),
        "merged_pr": int(merged_pr),
        "closing_issues": sorted(merged_issues),
        "dry_run": bool(dry_run),
        "available": True,
        "superseded": superseded,
        "closed": closed,
        "skipped": skipped,
        "generated_at": now_iso(),
    }


def _default_close_pr(repo_full: str, number: int) -> Any:
    return gh_cli.gh_api_write(f"/repos/{repo_full}/pulls/{number}", "PATCH", {"state": "closed"})


def _default_comment(repo_full: str, number: int, body: str) -> Any:
    return gh_cli.gh_api_write(f"/repos/{repo_full}/issues/{number}/comments", "POST", {"body": body})
