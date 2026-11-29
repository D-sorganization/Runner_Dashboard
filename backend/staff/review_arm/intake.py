"""Budgeted intake: one paged list per repo, confirmations only for candidates.

The read adapter owns GitHub header backoff (raise Backoff), required-check
confirmation at head, complete hold data, and exact-head run deduplication.
Incomplete/paginated label or run data must be reported as unavailable, never
as an empty list. The coordinator stops the cycle on a rate-limit refusal.
Repository failures are isolated (#4772): a transient gateway blip (502..504
or a load-dependent GraphQL resource-limit rejection) is retried within a
bound, then that repo is skipped for the cycle — one repo never aborts the
others and a snapshot that cannot be completed yields no candidates.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Protocol

from staff.review_arm.policy import DEFAULT_REPOS, HELD_PRS, Candidate, decide

log = logging.getLogger(__name__)


class Backoff(OSError):
    """GitHub primary/secondary rate limit; no more calls this cycle."""


#: List attempts per repo and cycle. gh_client already retries 5xx internally
#: for idempotent requests, so one bounded extra attempt clears load-dependent
#: GraphQL truncation without risking a stalled cycle (#4772).
RETRY_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 1.0
RETRY_BACKOFF_MAX_SECONDS = 2.0

# GhServerError/GhClientError carry the status; the gh CLI text and GraphQL
# resource-limit rejections only say it in the message (#4547 parity).
_TRANSIENT_TEXT = re.compile(r"\b(?:GitHub|HTTP)\s*50[2-4]\b|RESOURCE_LIMITS_EXCEEDED", re.IGNORECASE)


def _is_transient(exc: BaseException) -> bool:
    """Whether a snapshot failure is retryable weather rather than a verdict."""
    for attr in ("status_code", "last_status"):
        status = getattr(exc, attr, None)
        if isinstance(status, int) and not isinstance(status, bool) and 502 <= status <= 504:
            return True
    return bool(_TRANSIENT_TEXT.search(str(exc)))


class IntakeSource(Protocol):
    def list_open(self, repo: str) -> Iterable[Candidate]: ...
    def confirm(self, candidate: Candidate) -> Candidate: ...


class Intake:
    """Read-only adapter for the coordinator; no dispatch or arm capability."""

    def __init__(
        self,
        source: IntakeSource,
        *,
        repos: tuple[str, ...] = DEFAULT_REPOS,
        held_prs: frozenset[tuple[str, int]] = HELD_PRS,
        retry_attempts: int = RETRY_ATTEMPTS,
        backoff_seconds: float = RETRY_BACKOFF_SECONDS,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not repos or len(set(repos)) != len(repos):
            raise ValueError("repos must be nonempty and unique")
        if retry_attempts < 1:
            raise ValueError("retry_attempts must be >= 1")
        for repo in repos:
            Candidate(repo, 1, "0" * 40)
        self._source = source
        self._repos = repos
        self._held_prs = held_prs
        self._retry_attempts = retry_attempts
        self._backoff_seconds = backoff_seconds
        self._sleep = sleep

    def _snapshot(self, repo: str) -> list[Candidate] | None:
        """Complete open-PR snapshot for one repo, or None when the cycle skips it.

        Post: a list only when every page resolved (a half-walked repo is
        never mistaken for the repository's full state); Backoff always
        propagates — a rate-limit refusal stops the whole cycle.
        """
        for attempt in range(1, self._retry_attempts + 1):
            try:
                return list(self._source.list_open(repo))
            except Backoff:
                raise
            except Exception as exc:  # noqa: BLE001 — isolation: one repo never aborts the others (#4772)
                if _is_transient(exc) and attempt < self._retry_attempts:
                    delay = min(self._backoff_seconds * attempt, RETRY_BACKOFF_MAX_SECONDS)
                    log.warning("review-arm: %s snapshot transient failure (%s); retrying in %.1fs", repo, exc, delay)
                    self._sleep(delay)
                    continue
                log.warning(
                    "review-arm: %s snapshot unavailable after %d attempt(s); repo skipped this cycle: %s",
                    repo,
                    attempt,
                    exc,
                )
                return None
        return None

    def candidates(self) -> Iterable[Candidate]:
        for repo in self._repos:
            snapshot = self._snapshot(repo)
            if snapshot is None:
                continue
            for candidate in snapshot:
                if candidate.repo != repo:
                    raise ValueError("list source returned a candidate from another repository")
                preliminary = decide(
                    replace(candidate, checks_green=True, checks_head=candidate.head_sha), self._held_prs
                )
                if preliminary.action == "skip":
                    yield candidate
                    continue
                try:
                    confirmed = self._source.confirm(candidate)
                    if (confirmed.repo, confirmed.pr) != (candidate.repo, candidate.pr):
                        raise ValueError("confirmation target mismatch")
                    if confirmed.head_sha != candidate.head_sha:
                        yield replace(candidate, checks_green=False)
                    else:
                        yield confirmed
                except Backoff:
                    raise
                except Exception:  # noqa: BLE001 — missing holds/check evidence fails closed.
                    yield replace(candidate, holds_available=False)
