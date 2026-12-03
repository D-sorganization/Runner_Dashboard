"""Risk-tiered pre-merge review playbook (#4888 slice 2). Pure and shadow-only.

Normal PRs: one defect-only pass; after a fix, green checks merge without
re-review. High-risk PRs (security, CI, merge gates, scientific core, private
plant): two provider families, every fix re-reviewed. Unknown paths fail
closed to high. Not wired into ``policy.decide`` until Tier 1 post-merge
review clears the RD#4887 veto retest (``enabled: false``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from staff.review import PROVIDER_FAMILY

NORMAL = "normal"
HIGH = "high"
DEFAULT_PLAYBOOK_PATH = Path(__file__).resolve().parents[3] / "config" / "review_playbook.json"
REQUIRED_CLASSES = frozenset({"security", "ci", "merge-gate", "scientific-core", "private-plant"})
_MIN_PILOT_SAMPLES = 25


@dataclass(frozen=True)
class TierPolicy:
    review_passes: int
    post_fix_green_ci_merge: bool


@dataclass(frozen=True)
class RiskClass:
    paths: tuple[str, ...] = ()
    paths_only_in: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    repos: tuple[str, ...] = ()
    repo_prefixes: tuple[str, ...] = ()

    def matches(self, repo: str, paths: tuple[str, ...], labels: frozenset[str]) -> bool:
        if repo in self.repos or any(repo.startswith(p) for p in self.repo_prefixes):
            return True
        if labels & {label.casefold() for label in self.labels}:
            return True
        if self.paths_only_in and repo not in self.paths_only_in:
            return False
        return any(fnmatchcase(path.casefold(), pattern) for path in paths for pattern in self.paths)


@dataclass(frozen=True)
class PilotConfig:
    min_samples: int
    update_interval_hours: float
    prior_alpha: int
    prior_beta: int
    max_escape_rate: float
    decision_probability: float


@dataclass(frozen=True)
class PlaybookConfig:
    enabled: bool
    normal: TierPolicy
    high: TierPolicy
    risk_classes: Mapping[str, RiskClass]
    pilot: PilotConfig

    def tier(self, name: str) -> TierPolicy:
        return self.high if name == HIGH else self.normal


@dataclass(frozen=True)
class RiskAssessment:
    tier: str
    classes: tuple[str, ...]


@dataclass(frozen=True)
class PlaybookDecision:
    """``merge``, ``review`` (``needed`` more distinct families) or ``wait``."""

    action: str
    reason: str
    needed: int = 0


def _strs(raw: Mapping[str, Any], key: str) -> tuple[str, ...]:
    value = raw.get(key, [])
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{key} must be a list of nonempty strings")
    return tuple(value)


def _tier(raw: Mapping[str, Any], name: str) -> TierPolicy:
    passes = raw[name]["review_passes"]
    post_fix = raw[name]["post_fix_green_ci_merge"]
    if type(passes) is not int or passes < 1 or type(post_fix) is not bool:
        raise ValueError(f"tier {name} needs integer review_passes >= 1 and boolean post_fix_green_ci_merge")
    return TierPolicy(passes, post_fix)


def _pilot(raw: Mapping[str, Any]) -> PilotConfig:
    pilot = PilotConfig(
        min_samples=raw["min_samples"],
        update_interval_hours=float(raw["update_interval_hours"]),
        prior_alpha=raw["prior_alpha"],
        prior_beta=raw["prior_beta"],
        max_escape_rate=float(raw["max_escape_rate"]),
        decision_probability=float(raw["decision_probability"]),
    )
    if type(pilot.min_samples) is not int or pilot.min_samples < _MIN_PILOT_SAMPLES:
        raise ValueError(f"pilot min_samples must be an integer >= {_MIN_PILOT_SAMPLES}")
    if pilot.update_interval_hours <= 0:
        raise ValueError("pilot update_interval_hours must be positive")
    # Integer priors keep the Beta CDF exact (binomial-tail identity).
    for prior in (pilot.prior_alpha, pilot.prior_beta):
        if type(prior) is not int or prior < 1:
            raise ValueError("pilot priors must be integers >= 1")
    if not 0 < pilot.max_escape_rate < 1 or not 0.5 < pilot.decision_probability < 1:
        raise ValueError("pilot max_escape_rate must be in (0, 1) and decision_probability in (0.5, 1)")
    return pilot


def parse_playbook(raw: Mapping[str, Any]) -> PlaybookConfig:
    """Validate a playbook document. Post: high is never weaker than normal."""
    if type(raw.get("enabled")) is not bool:
        raise ValueError("enabled must be a boolean")
    normal, high = _tier(raw["tiers"], NORMAL), _tier(raw["tiers"], HIGH)
    if high.review_passes < 2 or high.post_fix_green_ci_merge:
        raise ValueError("high tier must require >= 2 provider families and re-review every fix")
    if high.review_passes < normal.review_passes:
        raise ValueError("high tier cannot require fewer passes than normal")
    classes = {
        name: RiskClass(
            paths=tuple(p.casefold() for p in _strs(spec, "paths")),
            paths_only_in=_strs(spec, "paths_only_in"),
            labels=_strs(spec, "labels"),
            repos=_strs(spec, "repos"),
            repo_prefixes=_strs(spec, "repo_prefixes"),
        )
        for name, spec in raw["risk_classes"].items()
    }
    if missing := REQUIRED_CLASSES - classes.keys():
        raise ValueError(f"risk_classes missing {sorted(missing)}")
    return PlaybookConfig(raw["enabled"], normal, high, classes, _pilot(raw["pilot"]))


def load_playbook(path: Path = DEFAULT_PLAYBOOK_PATH) -> PlaybookConfig:
    return parse_playbook(json.loads(path.read_text(encoding="utf-8")))


def classify_risk(
    cfg: PlaybookConfig, repo: str, paths: tuple[str, ...] | None, labels: Iterable[str]
) -> RiskAssessment:
    """Risk tier for a PR. ``paths=None`` (file list unknown) fails closed to high."""
    if paths is None:
        return RiskAssessment(HIGH, ("paths-unavailable",))
    folded = frozenset(label.strip().casefold() for label in labels)
    hits = tuple(name for name, rc in cfg.risk_classes.items() if rc.matches(repo, paths, folded))
    return RiskAssessment(HIGH if hits else NORMAL, hits)


def merge_requirement(
    cfg: PlaybookConfig,
    risk: RiskAssessment,
    *,
    approved_providers: Iterable[str],
    fixed_after_review: bool,
    checks_green: bool,
) -> PlaybookDecision:
    """Requirement for this head; unknown providers count 0, a family counts once."""
    policy = cfg.tier(risk.tier)
    families = {PROVIDER_FAMILY[p] for p in approved_providers if p in PROVIDER_FAMILY}
    if fixed_after_review and policy.post_fix_green_ci_merge:
        if not checks_green:
            return PlaybookDecision("wait", "checks_not_green")
        return PlaybookDecision("merge", f"{risk.tier}_post_fix_green_ci")
    needed = policy.review_passes - len(families)
    if needed > 0:
        return PlaybookDecision("review", f"{risk.tier}_needs_review", needed)
    if not checks_green:
        return PlaybookDecision("wait", "checks_not_green")
    return PlaybookDecision("merge", "normal_one_pass" if risk.tier == NORMAL else "high_two_provider")
