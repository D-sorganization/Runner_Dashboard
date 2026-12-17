"""Bounded open-PR scan budget for the merge shepherd (#4251).

The shepherd walks every configured repo's open-PR connection on each pass.
Per-request page caps bound one GraphQL document, but nothing bounded how
many pages — or PRs — one repo scan (and therefore one run) would pay for:
as a backlog grows (UpstreamDrift reached 61 open PRs on 2026-12-17) the
walk and its per-PR enrichment outlived the job window and the pass failed
closed having planned nothing.

Post: one repo scan admits at most ``max_pages`` successful pages and
``max_prs`` PR nodes, in deterministic oldest-first order. Spending either
cap while the connection still has a next page leaves ``exhausted`` set with
a resume cursor (the last examined page's ``endCursor``); the caller fails
closed on that scan rather than planning arms from a partial snapshot, and
the cursor names where a resumed scan continues.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: Successful pages one repo scan may read. At the default page size this
#: still covers the fleet's largest backlog; the PR cap below binds first.
DEFAULT_SCAN_MAX_PAGES = 20
#: PR nodes one repo scan may examine per run. 100 covers UpstreamDrift's
#: 61-PR backlog with headroom while bounding per-PR enrichment work.
DEFAULT_SCAN_MAX_PRS = 100


def _check_cap(name: str, value: Any) -> int:
    """Pre: ``value`` is a positive int cap. Post: the validated int."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


@dataclass
class ScanBudgetState:
    """Pages/PRs one repo scan has admitted, and where to resume from.

    Pre: ``max_pages`` and ``max_prs`` are positive ints.
    Post: a page admitted past either cap is truncated to the remaining PR
    budget, ``exhausted`` is set only when the connection still has more
    pages beyond what was admitted, and :meth:`resume_cursor` is the last
    examined page's end cursor.
    """

    max_pages: int = DEFAULT_SCAN_MAX_PAGES
    max_prs: int = DEFAULT_SCAN_MAX_PRS
    pages_read: int = 0
    prs_seen: int = 0
    exhausted: bool = False
    _resume_cursor: str | None = None

    def __post_init__(self) -> None:
        self.max_pages = _check_cap("max_pages", self.max_pages)
        self.max_prs = _check_cap("max_prs", self.max_prs)
        if self.pages_read < 0 or self.prs_seen < 0:
            raise ValueError("pages_read and prs_seen must be >= 0")

    def admit_page(
        self,
        nodes: Sequence[Mapping[str, Any]],
        *,
        end_cursor: str | None,
        has_next: bool,
    ) -> list[Mapping[str, Any]]:
        """Admit one fetched page's nodes up to the remaining PR budget.

        Pre: ``nodes`` are one connection page in scan order.
        Post: at most the remaining PR budget is returned; when the budget
        stops the scan with ``has_next`` still true, ``exhausted`` is set and
        ``end_cursor`` becomes the resume cursor.
        """
        remaining = max(0, self.max_prs - self.prs_seen)
        admitted = [node for node in nodes[:remaining] if isinstance(node, Mapping)]
        self.pages_read += 1
        self.prs_seen += len(admitted)
        truncated = len(admitted) < len(nodes)
        if has_next and (truncated or self.pages_read >= self.max_pages or self.prs_seen >= self.max_prs):
            self.exhausted = True
            self._resume_cursor = end_cursor
        return admitted

    def resume_cursor(self) -> str | None:
        """The cursor a resumed scan continues after, or ``None`` when complete."""
        return self._resume_cursor if self.exhausted else None


def sort_oldest_first(nodes: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return PR nodes in deterministic oldest-first order.

    Post: nodes sort by ``(createdAt, number)``; a node with no ``createdAt``
    sorts last (unknown age must never win the front of the queue), and equal
    stamps break on PR number so the order is stable across runs.
    """

    def key(node: Mapping[str, Any]) -> tuple[bool, str, int]:
        created = str(node.get("createdAt") or "")
        try:
            number = int(node.get("number") or 0)
        except (TypeError, ValueError):
            number = 0
        return (not created, created, number)

    return sorted((n for n in nodes if isinstance(n, Mapping)), key=key)
