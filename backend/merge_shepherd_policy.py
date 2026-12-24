"""Merge Shepherd budget, terminal-skip and check-page reuse policy (RD#5312).

Pure policy for the shepherd slice of #5312: a per-repo budget that grows
with backlog size (INV-B1: budget(N) >= N * PER_PR floor, capped by the pass
budget with truncation reported, never absorbed), fail-closed terminal-PR
classification (unknown state => walk), and within-pass check-page reuse
keyed by (head_sha, suite_id, cursor) with content-hash drift/forgery
detection. No GitHub I/O here: callers inject fetch callables (LOD), so the
reuse seam lives in exactly one place.

Constants: BASE retains the legacy flat 90 s allowance named in #5312; the
default PER_PR floor is a caller-supplied measured walk cost. The bundled
default derives from pr_inventory's existing 20 s check-runs fetch timeout
(one full page fetch), NOT from the relayed-unverified per-host latencies in
the issue — callers with measured walk costs should pass ``per_pr_sec``.
The pass cap default (780 s) is the 13-minute pass budget relayed in #5312;
callers must pass their confirmed cap when it differs.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass

log = logging.getLogger("dashboard.merge_shepherd_policy")

DEFAULT_BASE_SEC = 90.0
DEFAULT_PER_PR_SEC = 20.0
DEFAULT_CAP_SEC = 780.0

TERMINAL_STATES = frozenset({"draft", "hold", "changes_requested", "merge_state_blocked", "blocked"})


class ShepherdPolicyError(ValueError):
    """Base typed refusal for this module."""


class PageFetchError(ShepherdPolicyError):
    """Transport fetch failed; never paper over it with a stale page (G3)."""


class IncompletePageError(ShepherdPolicyError):
    """A required page is missing/null; no verdict may be assembled (G4)."""


class PageContentDriftError(ShepherdPolicyError):
    """Cached page content no longer matches its recorded hash (forged/drifted)."""


class PageCycleError(ShepherdPolicyError):
    """A ``next_cursor`` cycle was detected during a page walk."""


@dataclass(frozen=True)
class RepoBudget:
    budget_sec: int
    uncapped_sec: int
    truncated: bool


@dataclass(frozen=True)
class WalkPlan:
    live_prs: tuple[Mapping[str, object], ...]
    skipped_prs: tuple[Mapping[str, object], ...]
    budget: RepoBudget


def _finite_number(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number, got {type(value).__name__}")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {number!r}")
    return number


def _validate_count(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"backlog count must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"backlog count must be >= 0, got {value}")
    return value


def repo_budget(
    backlog: int,
    *,
    per_pr_sec: float = DEFAULT_PER_PR_SEC,
    base_sec: float = DEFAULT_BASE_SEC,
    cap_sec: float = DEFAULT_CAP_SEC,
) -> RepoBudget:
    """Budget for one repo: ``ceil(BASE + N * PER_PR)`` capped at the pass cap.

    Pre: ``backlog`` a non-bool int >= 0; ``per_pr_sec`` finite > 0;
    ``base_sec`` finite >= 0; ``cap_sec`` finite >= base_sec.
    Post: budget >= min(cap, N * PER_PR) and monotone in N; ``truncated``
    is True iff the cap bound the result (G2: callers must report it).
    """
    count = _validate_count(backlog)
    per_pr = _finite_number("per_pr_sec", per_pr_sec)
    base = _finite_number("base_sec", base_sec)
    cap = _finite_number("cap_sec", cap_sec)
    if per_pr <= 0:
        raise ValueError(f"per_pr_sec must be > 0, got {per_pr}")
    if base < 0:
        raise ValueError(f"base_sec must be >= 0, got {base}")
    if cap < base:
        raise ValueError(f"cap_sec ({cap}) must be >= base_sec ({base})")
    uncapped = math.ceil(base + count * per_pr)
    budget = min(uncapped, math.ceil(cap))
    return RepoBudget(budget_sec=budget, uncapped_sec=uncapped, truncated=budget < uncapped)


def _normalise_state(state: object) -> str | None:
    if not isinstance(state, str):
        return None
    normalised = state.strip().lower().replace("-", "_").replace(" ", "_")
    return normalised or None


def is_terminal_state(state: object) -> bool:
    """True only for recognised terminal states; unknown/missing walks (G1)."""
    normalised = _normalise_state(state)
    return normalised is not None and normalised in TERMINAL_STATES


def should_walk_pr(pr: Mapping[str, object]) -> bool:
    """Classify one PR snapshot at walk time (G6); fail-closed on unknown.

    Reads ``draft`` (only a literal ``True`` counts), ``state`` /
    ``mergeable_state``, and ``review_decision`` / ``reviewDecision`` via
    ``.get`` — the single place PR internals are interpreted (LOD).
    """
    if pr.get("draft") is True:
        return False
    for key in ("state", "mergeable_state"):
        if is_terminal_state(pr.get(key)):
            return False
    review = _normalise_state(pr.get("review_decision", pr.get("reviewDecision")))
    if review == "changes_requested":
        return False
    return True


def _page_hash(page: object) -> str:
    payload = json.dumps(page, sort_keys=True, default=repr).encode()
    return hashlib.sha256(payload).hexdigest()


class PageCache:
    """Within-pass check-page cache keyed by (head_sha, suite_id, cursor).

    ``cursor=None`` is the confirmed first-page sentinel. Stored pages are
    deep-copied and hash-pinned; a mutated/forged record raises
    :class:`PageContentDriftError` instead of serving a blended verdict.
    """

    def __init__(self) -> None:
        self._pages: dict[tuple[str, str, str], tuple[object, str]] = {}

    @staticmethod
    def _key(head_sha: object, suite_id: object, cursor: object) -> tuple[str, str, str]:
        if not isinstance(head_sha, str) or not head_sha.strip():
            raise ValueError("head_sha must be a non-empty string")
        if not isinstance(suite_id, str) or not suite_id.strip():
            raise ValueError("suite_id must be a non-empty string")
        if cursor is None:
            cursor_key: str = ""
        elif isinstance(cursor, str):
            cursor_key = cursor
        else:
            raise TypeError(f"cursor must be a string or None, got {type(cursor).__name__}")
        return (head_sha, suite_id, cursor_key)

    def get_or_fetch(
        self,
        head_sha: str,
        suite_id: str,
        cursor: str | None,
        fetch: Callable[[], object],
        *,
        refresh: bool = False,
    ) -> object:
        key = self._key(head_sha, suite_id, cursor)
        cached = self._pages.get(key)
        if cached is not None and not refresh:
            page, pinned_hash = cached
            if _page_hash(page) != pinned_hash:
                raise PageContentDriftError(f"cached page {key!r} content drifted from its recorded hash")
            return page
        fresh = fetch()
        if fresh is None:
            raise IncompletePageError(f"null check-suite page for {key!r}")
        fresh_hash = _page_hash(fresh)
        if cached is not None and fresh_hash != cached[1]:
            raise PageContentDriftError(f"refetched page {key!r} differs from the recorded page content")
        stored = copy.deepcopy(fresh)
        self._pages[key] = (stored, fresh_hash)
        return stored

    def __len__(self) -> int:
        return len(self._pages)


def walk_pages(fetch_page: Callable[[str | None], tuple[object, str | None]]) -> list[object]:
    """Iteratively walk cursor pages; a repeated cursor is a typed cycle error."""
    pages: list[object] = []
    visited: set[str | None] = set()
    cursor: str | None = None
    while cursor not in visited:
        visited.add(cursor)
        page, next_cursor = fetch_page(cursor)
        if page is None:
            raise IncompletePageError(f"null check-suite page at cursor {cursor!r}")
        pages.append(page)
        if next_cursor is None:
            return pages
        cursor = next_cursor
    raise PageCycleError(f"check-page cursor cycle detected at {cursor!r}")


def _validate_pr_number(pr: Mapping[str, object]) -> int:
    number = pr.get("number")
    if isinstance(number, bool) or not isinstance(number, int):
        raise TypeError(f"PR number must be an int, got {type(number).__name__}")
    if number <= 0:
        raise ValueError(f"PR number must be > 0, got {number}")
    return number


def plan_walks(
    prs: Iterable[Mapping[str, object]],
    *,
    per_pr_sec: float = DEFAULT_PER_PR_SEC,
    base_sec: float = DEFAULT_BASE_SEC,
    cap_sec: float = DEFAULT_CAP_SEC,
) -> WalkPlan:
    """Dedupe by PR number, classify at walk time, budget on the live count.

    Invariant: no PR is walked twice in one pass; terminal PRs contribute
    no walk and therefore no budget beyond the base allowance.
    """
    seen: set[int] = set()
    live: list[Mapping[str, object]] = []
    skipped: list[Mapping[str, object]] = []
    for pr in prs:
        number = _validate_pr_number(pr)
        if number in seen:
            continue
        seen.add(number)
        (live if should_walk_pr(pr) else skipped).append(pr)
    budget = repo_budget(len(live), per_pr_sec=per_pr_sec, base_sec=base_sec, cap_sec=cap_sec)
    return WalkPlan(live_prs=tuple(live), skipped_prs=tuple(skipped), budget=budget)


__all__: Sequence[str] = (
    "DEFAULT_BASE_SEC",
    "DEFAULT_CAP_SEC",
    "DEFAULT_PER_PR_SEC",
    "TERMINAL_STATES",
    "IncompletePageError",
    "PageCache",
    "PageContentDriftError",
    "PageCycleError",
    "PageFetchError",
    "RepoBudget",
    "ShepherdPolicyError",
    "WalkPlan",
    "is_terminal_state",
    "plan_walks",
    "repo_budget",
    "should_walk_pr",
    "walk_pages",
)
