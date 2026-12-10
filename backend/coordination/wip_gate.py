"""Creation-time WIP admission and GitHub-computed ``opened_while_over_cap`` (#5068, Board O2/O5).

A PR is active from when it becomes non-draft (opened ready, or readied later as Tools#6307 was) until it closes,
unless held. Each PR counts once in its own repo, so an N-repo fan-out counts N (O2). Identity is resolved first.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

FLEET_ACTIVE_CAP = 10
REPO_ACTIVE_CAP = 4
HOLD_LABEL = "wip-gate:held"
HELD_LABELS = frozenset({"do-not-merge", "needs-owner", "needs-canonical-model", HOLD_LABEL})
UNKNOWN = "unknown"
OWNER = "owner"
_OWNER_LOGINS = frozenset({"dieterolson"})
_BOT_RE = re.compile(r"d-sorg(codex|claude|gemini|agy|cursor|deepseek|general)agent")
_BOT_ALIASES = {"agy": "antigravity", "general": "fleet"}
_RD_APP_STEM = "d-sorg-runner-dashboard"


@dataclass(frozen=True)
class PrRecord:
    """One PR as GitHub reports it. ``activated_at`` is None while the PR is still a draft."""

    repo: str
    number: int
    author: str
    created_at: datetime
    activated_at: datetime | None
    closed_at: datetime | None = None
    labels: frozenset[str] = frozenset()
    promoted_by: str = ""

    @property
    def held(self) -> bool:
        return bool(self.labels & HELD_LABELS)

    @property
    def identity(self) -> str:
        return opening_identity(self.author, self.labels)

    def active_at(self, at: datetime) -> bool:
        """Non-draft, unheld and open at ``at``."""
        if self.activated_at is None or self.held or self.activated_at > at:
            return False
        return self.closed_at is None or self.closed_at > at


@dataclass(frozen=True)
class Admission:
    allowed: bool
    reason: str
    fleet_active: int
    repo_active: int


@dataclass(frozen=True)
class OverCapReport:
    rows: tuple[tuple[PrRecord, str], ...]

    @property
    def total(self) -> int:
        return len(self.rows)

    @property
    def by_identity(self) -> dict[str, int]:
        return dict(Counter(pr.identity for pr, _ in self.rows))


def parse_time(raw: object) -> datetime:
    """GitHub ISO-8601 (``...Z``) to an aware UTC datetime. Raises ValueError on junk."""
    return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(UTC)


def opening_identity(author: str, labels: Iterable[str] = ()) -> str:
    """One ``agent:<id>`` label wins; otherwise the fleet App login decides; else ``unknown``."""
    agents = {lab.removeprefix("agent:").strip().lower() for lab in labels if lab.startswith("agent:")}
    if len(agents) > 1:
        return UNKNOWN
    if agents:
        return agents.pop() or UNKNOWN
    stem = author.strip().lower().removeprefix("app/").removesuffix("[bot]")
    if stem in _OWNER_LOGINS:
        return OWNER
    if stem == _RD_APP_STEM:
        return "runner-dashboard"
    match = _BOT_RE.fullmatch(stem)
    return _BOT_ALIASES.get(match[1], match[1]) if match else UNKNOWN


def _counts(records: Iterable[PrRecord], repo: str, at: datetime) -> tuple[int, int]:
    active = [r for r in records if r.active_at(at)]
    return len(active), sum(1 for r in active if r.repo.lower() == repo.lower())


def _cap_reason(fleet: int, in_repo: int) -> str | None:
    if fleet >= FLEET_ACTIVE_CAP:
        return "fleet_cap"
    return "repo_cap" if in_repo >= REPO_ACTIVE_CAP else None


def admission(records: Sequence[PrRecord], repo: str, identity: str, *, at: datetime) -> Admission:
    """May ``identity`` add one more active PR to ``repo`` at ``at``? Identity is checked before counting."""
    fleet, in_repo = _counts(records, repo, at)
    reason = "unknown_identity" if identity == UNKNOWN else _cap_reason(fleet, in_repo)
    return Admission(reason is None, reason or "ok", fleet, in_repo)


def _admitted_over_cap(records: Sequence[PrRecord]) -> list[tuple[PrRecord, str]]:
    """Replay activations in order; ties break on (repo, number) so a fan-out is counted PR by PR."""
    timeline = sorted(
        ((r.activated_at, r) for r in records if r.activated_at is not None),
        key=lambda t: (t[0], t[1].repo, t[1].number),
    )
    prs = [pr for _, pr in timeline]
    over = []
    for idx, (at, pr) in enumerate(timeline):
        reason = _cap_reason(*_counts(prs[:idx], pr.repo, at))
        if reason:
            over.append((pr, reason))
    return over


def opened_while_over_cap(records: Sequence[PrRecord], *, since: datetime | None = None) -> OverCapReport:
    """Board metric from GitHub data alone: PRs that became active (at or after ``since``) over a full cap."""
    over = _admitted_over_cap(records)
    keep = [
        (pr, why) for pr, why in over if since is None or (pr.activated_at is not None and pr.activated_at >= since)
    ]
    return OverCapReport(tuple(keep))


def plan_backstop_holds(records: Sequence[PrRecord]) -> list[PrRecord]:
    """Open, unheld, agent-opened PRs that became active over the cap: the repo backstop holds these."""
    return [
        pr for pr, _ in _admitted_over_cap(records) if pr.closed_at is None and not pr.held and pr.identity != OWNER
    ]
