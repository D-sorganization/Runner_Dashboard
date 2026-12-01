"""Read-only GitHub snapshot adapter for review-arm intake (Refs #4772).

Decoupled from Merge Shepherd's heavy ``OPEN_PRS_QUERY``: the bulk snapshot
carries only the fields intake needs to judge eligibility, fetched as
``first: 25`` pages with cursor traversal. One ``first: 100`` request with
comment, review, commit and file history per PR is what GitHub 502/504- or
resource-limit-truncates on UpstreamDrift-sized repos. Verdict/comment
history is never bulk-fetched; local ``context`` supplies holds, review
history and ledger state, and ``confirm`` fetches required checks only for
eligible candidates. Truncated history is reported as unavailable, never as
absence, and nothing is yielded until every page resolved.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from staff.review_arm.intake import Backoff
from staff.review_arm.policy import Candidate

#: Items per GraphQL page; 25 keeps nested-node cost under GitHub's live
#: per-query resource budget (verified against UpstreamDrift, #4772).
PAGE_SIZE = 25
#: 20 pages cover the fleet's largest open-PR backlog; a walk longer than
#: this is stuck and must fail closed instead of looping forever.
MAX_PAGES = 20

PR_PAGE_QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 25, after: $after) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        isDraft
        mergeable
        mergeStateStatus
        headRefOid
        headRefName
        baseRefName
        createdAt
        author { login }
        labels(first: 100) { pageInfo { hasNextPage } nodes { name } }
        autoMergeRequest { enabledAt }
        mergeQueueEntry { position }
      }
    }
  }
}
"""


def graphql_error_suffix(payload: Any) -> str:
    """Keep GraphQL error kinds in the message so intake can spot 502-class truncation."""
    errors = payload.get("errors") if isinstance(payload, Mapping) else None
    kinds = sorted(
        {
            str((err.get("extensions") or {}).get("code") or err.get("type") or "")
            for err in errors or []
            if isinstance(err, Mapping)
        }
        - {""}
    )
    return f" ({','.join(kinds)[:200]})" if kinds else ""


def _history_truncated(comments: Any) -> bool:
    """True when a carried comment page is incomplete; verdict markers may live outside it.

    Absence is fine (the slim snapshot never requests comments); a requested
    page that GitHub truncated is not, so an explicit both-ways-false pageInfo
    is the only clear signal (AD#5918, #4772).
    """
    if comments is None:
        return False
    if not isinstance(comments, Mapping):
        return True
    info = comments.get("pageInfo")
    if not isinstance(info, Mapping):
        return True
    return bool(info.get("hasNextPage") or info.get("hasPreviousPage"))


def query_page(owner: str, repo: str, after: str | None = None) -> Mapping[str, Any]:
    """Called on a worker thread; shared client owns App auth and rate headers."""
    import gh_client

    async def fetch() -> Mapping[str, Any]:
        try:
            payload = await gh_client.post(
                "graphql",
                json={"query": PR_PAGE_QUERY, "variables": {"owner": owner, "name": repo, "after": after}},
                idempotent=True,
            )
        except gh_client.GhRateLimited as exc:
            raise Backoff(f"GitHub rate limited; retry after {exc.retry_after_seconds}s") from exc
        if not isinstance(payload, Mapping) or payload.get("errors"):
            raise OSError(f"GitHub snapshot unavailable{graphql_error_suffix(payload)}")
        data = payload.get("data")
        if not isinstance(data, Mapping):
            raise OSError("GitHub snapshot has no data")
        return data

    return asyncio.run(fetch())


class GitHubSource:
    def __init__(
        self,
        *,
        context: Callable[[Candidate], Candidate],
        confirm: Callable[[Candidate], Candidate],
        query: Callable[[str, str, str | None], Mapping[str, Any]] = query_page,
    ) -> None:
        self._query = query
        self._context = context
        self._confirm = confirm

    def _connection(self, repo: str, after: str | None) -> Mapping[str, Any]:
        data = self._query("D-sorganization", repo, after)
        connection = (data.get("repository") or {}).get("pullRequests")
        if not isinstance(connection, Mapping):
            raise OSError(f"{repo} snapshot has no pullRequests connection")
        return connection

    def list_open(self, repo: str) -> Iterable[Candidate]:
        Candidate(repo, 1, "0" * 40)
        nodes: list[Mapping[str, Any]] = []
        after: str | None = None
        for _ in range(MAX_PAGES):
            connection = self._connection(repo, after)
            nodes.extend(connection.get("nodes") or [])
            info = connection.get("pageInfo") or {}
            if not info.get("hasNextPage", True):
                break
            after = info.get("endCursor") or None
            if not after:
                raise OSError(f"{repo} open PR pagination lost its cursor; no actions planned")
        else:
            raise OSError(f"{repo} open PR pagination exceeded {MAX_PAGES} pages; no actions planned")
        for node in nodes:
            labels = node.get("labels", {})
            c = Candidate(
                repo,
                int(node["number"]),
                node["headRefOid"],
                author_login=str((node.get("author") or {}).get("login") or ""),
                title=str(node.get("title", "")),
                draft=node.get("isDraft", True),
                mergeable=str(node.get("mergeable", "UNKNOWN")),
                merge_state=str(node.get("mergeStateStatus", "UNKNOWN")),
                labels=tuple(str(row["name"]) for row in labels.get("nodes", [])),
                armed=bool(node.get("autoMergeRequest")),
                in_merge_queue=bool(node.get("mergeQueueEntry")),
                # #4816 admission evidence: refs + immutable createdAt (clean-ready lower bound).
                head_ref=str(node.get("headRefName") or ""),
                base_ref=str(node.get("baseRefName") or ""),
                ready_since=str(node.get("createdAt") or ""),
            )
            enriched = self._context(c)
            if (enriched.repo, enriched.pr, enriched.head_sha) != (c.repo, c.pr, c.head_sha):
                raise ValueError("context changed the snapshot target")
            if labels.get("pageInfo", {}).get("hasNextPage", True) or _history_truncated(node.get("comments")):
                enriched = replace(enriched, holds_available=False)
            yield enriched

    def confirm(self, candidate: Candidate) -> Candidate:
        return self._confirm(candidate)
