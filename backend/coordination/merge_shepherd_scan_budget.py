"""Bounded open-PR scan budget for the merge shepherd (#4251).

The shepherd walks every configured repo's open-PR connection on each pass.
Per-request page caps bound one GraphQL document, but nothing bounded how
many pages — or PRs — one repo scan (and therefore one run) would pay for:
as a backlog grows (UpstreamDrift reached 61 open PRs on 2026-12-17) the
walk and its per-PR enrichment outlived the job window and the pass failed
closed having planned nothing.

Post: one repo scan admits at most ``max_pages`` successful pages and
``max_prs`` PR nodes, in deterministic oldest-first order. Spending either
cap — including a mid-page truncation on the connection's final page —
leaves ``exhausted`` set. The production walk does not resume: it raises
on exhaustion before returning any page, so no eligibility decision is
ever made on a partial snapshot, and the next pass rescans oldest-first.
``resume_cursor`` is the exact continuation point a caller *with*
per-node edge cursors could resume from (the last admitted node's
cursor, never the fetched page's end cursor, which would skip nodes
the budget never admitted).

The same bound covers check-run/check-suite enrichment (the 19:04Z
failure was ``repo_scan_budget_exhausted`` while reading a check-run
page): :class:`CheckPageBudget` caps the total enrichment pages one
repo scan may issue, and the enricher adds a per-PR cap on top of the
existing per-suite caps. A spent budget stops issuing pages and leaves
the affected suites truncated, so those PRs fail closed individually
instead of the repo scan dying on its time window.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: Successful pages one repo scan may read. At the default page size this
#: covers 20 * 25 = 500 open PRs, matching main's pre-budget ceiling.
DEFAULT_SCAN_MAX_PAGES = 20
#: PR nodes one repo scan may examine per run. 500 matches main's
#: OPEN_PR_MAX_PAGES (20) * OPEN_PR_PAGE_SIZE (25) ceiling so no repo
#: regresses below main's capacity while cursor persistence is separate.
DEFAULT_SCAN_MAX_PRS = 500

#: Extra check-run pages one repo scan may issue across all PRs. Sized so
#: the representative workload (a dozen merge-group suites needing two
#: extra pages each) completes, while a pathological backlog stops
#: issuing pages long before the per-repo time window expires.
DEFAULT_CHECK_RUN_PAGES_PER_SCAN = 60
#: Extra check-suite pages one repo scan may issue across all PRs.
DEFAULT_CHECK_SUITE_PAGES_PER_SCAN = 60
#: Extra check pages (suite + run) one PR's enrichment may issue.
DEFAULT_CHECK_PAGES_PER_PR = 10


def _check_cap(name: str, value: Any) -> int:
    """Pre: ``value`` is a positive int cap. Post: the validated int."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _env_positive_int(env_name: str, default: int) -> int:
    """Read a positive-int override from ``os.environ`` or return ``default``."""
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be a positive int, got {raw!r}") from exc
    return _check_cap(env_name, parsed)


def scan_max_pages() -> int:
    """Return the configured per-repo open-PR page cap."""
    return _env_positive_int("MERGE_SHEPHERD_SCAN_MAX_PAGES", DEFAULT_SCAN_MAX_PAGES)


def scan_max_prs() -> int:
    """Return the configured per-repo open-PR node cap."""
    return _env_positive_int("MERGE_SHEPHERD_SCAN_MAX_PRS", DEFAULT_SCAN_MAX_PRS)


def check_run_pages_per_scan() -> int:
    """Return the configured per-scan check-run page cap."""
    return _env_positive_int("MERGE_SHEPHERD_CHECK_RUN_PAGES_PER_SCAN", DEFAULT_CHECK_RUN_PAGES_PER_SCAN)


def check_suite_pages_per_scan() -> int:
    """Return the configured per-scan check-suite page cap."""
    return _env_positive_int("MERGE_SHEPHERD_CHECK_SUITE_PAGES_PER_SCAN", DEFAULT_CHECK_SUITE_PAGES_PER_SCAN)


def check_pages_per_pr() -> int:
    """Return the configured per-PR check-page cap."""
    return _env_positive_int("MERGE_SHEPHERD_CHECK_PAGES_PER_PR", DEFAULT_CHECK_PAGES_PER_PR)


def validate_budget_env_overrides() -> None:
    """Validate all merge-shepherd budget environment overrides upfront at pass start."""
    scan_max_pages()
    scan_max_prs()
    check_run_pages_per_scan()
    check_suite_pages_per_scan()
    check_pages_per_pr()


@dataclass
class ScanBudgetState:
    """Pages/PRs one repo scan has admitted, and the exact resume cursor.

    Pre: ``max_pages`` and ``max_prs`` are positive ints; ``start_cursor``
    is the cursor the scan started after (``None`` at the connection head).
    Post: a page admitted past either cap is truncated to the remaining PR
    budget and sets ``exhausted`` — on any page, final included. When
    ``node_cursors`` are supplied, :meth:`resume_cursor` is the last
    *admitted* node's cursor; without them it is the previous page's end
    cursor (a page restart, which re-reads the truncated page).
    """

    max_pages: int = DEFAULT_SCAN_MAX_PAGES
    max_prs: int = DEFAULT_SCAN_MAX_PRS
    pages_read: int = 0
    prs_seen: int = 0
    exhausted: bool = False
    start_cursor: str | None = None
    _resume_cursor: str | None = None
    _prev_end_cursor: str | None = None

    def __post_init__(self) -> None:
        self.max_pages = _check_cap("max_pages", self.max_pages)
        self.max_prs = _check_cap("max_prs", self.max_prs)
        if self.pages_read < 0 or self.prs_seen < 0:
            raise ValueError("pages_read and prs_seen must be >= 0")
        if self.start_cursor is not None and not isinstance(self.start_cursor, str):
            raise ValueError("start_cursor must be a string or None")
        self._prev_end_cursor = self.start_cursor

    def admit_page(
        self,
        nodes: Sequence[Mapping[str, Any]],
        *,
        end_cursor: str | None,
        has_next: bool,
        node_cursors: Sequence[str | None] | None = None,
    ) -> list[Mapping[str, Any]]:
        """Admit one fetched page's nodes up to the remaining PR budget.

        Pre: ``nodes`` are one connection page in scan order;
        ``node_cursors``, when given, parallels ``nodes`` (edge cursor per
        node). Post: at most the remaining PR budget is returned; non-Mapping
        (null) connection nodes are ignored without triggering truncation;
        when the budget stops the scan — mid-page truncation on any page, or a
        cap spent with ``has_next`` still true — ``exhausted`` is set and the
        resume cursor names the last admitted node.
        """
        if node_cursors is not None and len(node_cursors) != len(nodes):
            raise ValueError("node_cursors must parallel nodes")
        remaining = max(0, self.max_prs - self.prs_seen)
        mapping_positions = [i for i, node in enumerate(nodes) if isinstance(node, Mapping)]
        admitted_positions = mapping_positions[:remaining]
        admitted = [nodes[i] for i in admitted_positions]
        self.pages_read += 1
        self.prs_seen += len(admitted)
        truncated = len(admitted) < len(mapping_positions)
        if truncated or (has_next and (self.pages_read >= self.max_pages or self.prs_seen >= self.max_prs)):
            self.exhausted = True
            if truncated and admitted_positions and node_cursors is not None:
                self._resume_cursor = node_cursors[admitted_positions[-1]]
            elif truncated:
                self._resume_cursor = self._prev_end_cursor
            else:
                self._resume_cursor = end_cursor
        self._prev_end_cursor = end_cursor
        return admitted

    def resume_cursor(self) -> str | None:
        """The cursor an exact resumed scan continues after, or ``None`` when complete."""
        return self._resume_cursor if self.exhausted else None


@dataclass
class CheckPageBudget:
    """Total check-suite/run enrichment pages one repo scan (or PR) may issue.

    Pre: both caps are positive ints or ``None`` (unbounded). Post:
    :meth:`admit_run` / :meth:`admit_suite` charge one page and return True
    while budget remains; once spent they return False and charge nothing,
    so the caller stops paging and leaves the connection truncated
    (fail-closed for that PR, never a repo-wide time-window death).
    """

    max_run_pages: int | None = DEFAULT_CHECK_RUN_PAGES_PER_SCAN
    max_suite_pages: int | None = DEFAULT_CHECK_SUITE_PAGES_PER_SCAN
    run_pages_used: int = 0
    suite_pages_used: int = 0

    def __post_init__(self) -> None:
        if self.max_run_pages is not None:
            self.max_run_pages = _check_cap("max_run_pages", self.max_run_pages)
        if self.max_suite_pages is not None:
            self.max_suite_pages = _check_cap("max_suite_pages", self.max_suite_pages)
        if self.run_pages_used < 0 or self.suite_pages_used < 0:
            raise ValueError("check page counters must be >= 0")

    @property
    def run_exhausted(self) -> bool:
        return self.max_run_pages is not None and self.run_pages_used >= self.max_run_pages

    @property
    def suite_exhausted(self) -> bool:
        return self.max_suite_pages is not None and self.suite_pages_used >= self.max_suite_pages

    def admit_run(self) -> bool:
        """Charge one check-run page. Post: False with no charge when spent."""
        if self.run_exhausted:
            return False
        self.run_pages_used += 1
        return True

    def admit_suite(self) -> bool:
        """Charge one check-suite page. Post: False with no charge when spent."""
        if self.suite_exhausted:
            return False
        self.suite_pages_used += 1
        return True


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
