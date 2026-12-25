"""Observation-only shadow of the risk-tiered playbook beside the live arm decision (#4888 slice 3).

The playbook is not in the decision path and ``config/review_playbook.json`` stays
``enabled: false``. This module answers one question per candidate head: *what would
the playbook demand here, and does the current policy agree?* Nothing downstream
reads the answer; it exists to accumulate agreement evidence for the #4887/#4897 gate.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from functools import lru_cache

from staff.review_arm.playbook import PlaybookConfig, classify_risk, load_playbook, merge_requirement
from staff.review_arm.policy import Decision


@lru_cache(maxsize=1)
def default_playbook() -> PlaybookConfig:
    """The bundled playbook, parsed once per process (it is read-only evidence)."""
    return load_playbook()


@dataclass(frozen=True)
class ShadowComparison:
    """What the playbook would require at one head, next to what policy decided.

    ``agrees`` maps the two gate outcomes onto one predicate: policy ``arm`` and
    playbook ``merge`` both mean "this head may land", everything else does not.
    """

    tier: str
    classes: tuple[str, ...]
    playbook_action: str
    playbook_reason: str
    playbook_needed: int
    policy_action: str
    policy_reason: str
    agrees: bool

    def as_dict(self) -> dict[str, object]:
        """Flatten for the decision journal; values keep their frozen types."""
        return asdict(self)


@dataclass(frozen=True)
class ShadowSummary:
    """Agreement evidence accumulated from the arm decision journal (#4888).

    Pre: every field is a non-negative count.
    Post: ``compared == agree + disagree``; ``disagreement_rate`` is ``None``
    until at least one comparison exists, so an empty journal never reads 0%.
    """

    agree: int
    disagree: int
    unavailable: int

    @property
    def compared(self) -> int:
        return self.agree + self.disagree

    @property
    def disagreement_rate(self) -> float | None:
        return None if self.compared == 0 else self.disagree / self.compared

    def as_dict(self) -> dict[str, object]:
        """Flatten for the read-only status surface."""
        return {
            "agree": self.agree,
            "disagree": self.disagree,
            "unavailable": self.unavailable,
            "compared": self.compared,
            "disagreement_rate": self.disagreement_rate,
        }


def summarize_shadow(entries: Iterable[Mapping[str, object]]) -> ShadowSummary:
    """Count shadow journal entries over a fixed journal window.

    Pre: ``entries`` are decision-journal mappings.
    Post: pure and order-independent. Entries for other events are ignored, as are
    shadow entries whose ``agrees`` is not a boolean, so a malformed note cannot
    inflate the evidence. Unavailable notes raise ``unavailable`` but never the
    denominator.
    """
    agree = disagree = unavailable = 0
    for entry in entries:
        if entry.get("event") != "shadow":
            continue
        if entry.get("status") == "unavailable":
            unavailable += 1
            continue
        agrees = entry.get("agrees")
        if agrees is True:
            agree += 1
        elif agrees is False:
            disagree += 1
    return ShadowSummary(agree, disagree, unavailable)


def evaluate_shadow(
    cfg: PlaybookConfig,
    *,
    repo: str,
    labels: Iterable[str],
    file_paths: tuple[str, ...] | None,
    approved_providers: Iterable[str],
    fixed_after_review: bool,
    checks_green: bool,
    policy: Decision,
    author_provider: str = "",
    author_model: str = "",
) -> ShadowComparison:
    """Compare playbook and policy at one head.

    Pre: ``policy`` is the decision the live path reached for this head.
    Post: pure and side-effect free; ``file_paths=None`` fails closed to high tier
    and therefore reports a disagreement rather than guessing.
    """
    risk = classify_risk(cfg, repo, file_paths, labels)
    verdict = merge_requirement(
        cfg,
        risk,
        approved_providers=approved_providers,
        fixed_after_review=fixed_after_review,
        checks_green=checks_green,
        author_provider=author_provider,
        author_model=author_model,
    )
    return ShadowComparison(
        tier=risk.tier,
        classes=risk.classes,
        playbook_action=verdict.action,
        playbook_reason=verdict.reason,
        playbook_needed=verdict.needed,
        policy_action=policy.action,
        policy_reason=policy.reason,
        agrees=(policy.action == "arm") == (verdict.action == "merge"),
    )
