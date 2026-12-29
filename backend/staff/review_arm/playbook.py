"""Risk-tiered pre-merge review playbook (#4888).

The playbook stays shadow-only (``enabled: false``) until the #4897 Barb/Bob veto
retest PASS is recorded in ``precondition_gate``; activating it without that
machine-readable receipt raises :class:`PlaybookActivationError`.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any

from head_sha import FULL_SHA_CHARS, is_canonical_head_sha
from staff.review import PROVIDER_FAMILY, _resolved_family

NORMAL = "normal"
HIGH = "high"
DEFAULT_PLAYBOOK_PATH = Path(__file__).resolve().parents[3] / "config" / "review_playbook.json"
REQUIRED_CLASSES = frozenset({"security", "ci", "merge-gate", "scientific-core", "private-plant"})
_MIN_PILOT_SAMPLES = 25
_ALLOWED_RECORDERS = frozenset({"barb", "bob"})
_REQUIRED_GATE_ISSUE = "#4897"
_EVIDENCE_RE = re.compile(r"^(?:https?://\S+|[A-Za-z][\w.-]*(?:[:#/-][\w.-]+)+)$")


class PlaybookActivationError(ValueError):
    """The playbook asked to go live without a verifiable #4897 retest receipt."""


@dataclass(frozen=True)
class PreconditionGate:
    """Machine-readable #4897 retest receipt guarding ``enabled: true``."""

    issue_ref: str = ""
    required_verdict: str = "PASS"
    recorded_verdict: str = ""
    recorded_by: str = ""
    recorded_head_sha: str = ""
    recorded_at: str = ""
    evidence_ref: str = ""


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
    required_families: int = 2

    def matches(self, repo: str, paths: tuple[str, ...], labels: frozenset[str]) -> bool:
        # Paths and labels already match case-insensitively; repo names must too,
        # or a differently-cased repo silently downgrades a high-risk class.
        folded_repo = repo.casefold()
        if folded_repo in {r.casefold() for r in self.repos} or any(
            folded_repo.startswith(p.casefold()) for p in self.repo_prefixes
        ):
            return True
        if labels & {label.casefold() for label in self.labels}:
            return True
        if self.paths_only_in and folded_repo not in {r.casefold() for r in self.paths_only_in}:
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
class SequentialStopConfig:
    """Alert bound and credible-interval width for the Bayesian stop rule."""

    alert_escape_rate: float = 0.2
    credible_interval: float = 0.95


@dataclass(frozen=True)
class PlaybookConfig:
    enabled: bool
    normal: TierPolicy
    high: TierPolicy
    risk_classes: Mapping[str, RiskClass]
    pilot: PilotConfig
    precondition_gate: PreconditionGate = field(default_factory=PreconditionGate)
    allow_same_provider_fallback_standard: bool = False
    sequential_stop: SequentialStopConfig = field(default_factory=SequentialStopConfig)

    def tier(self, name: str) -> TierPolicy:
        if name == HIGH:
            return self.high
        if name == NORMAL:
            return self.normal
        raise ValueError(f"unknown tier: {name!r}")


@dataclass(frozen=True)
class RiskAssessment:
    tier: str
    classes: tuple[str, ...]
    required_families: int = 1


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


def _finite_float(raw: Mapping[str, Any], key: str) -> float:
    value = raw[key]
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"pilot {key} must be a finite number")
    return float(value)


def _pilot(raw: Mapping[str, Any]) -> PilotConfig:
    pilot = PilotConfig(
        min_samples=raw["min_samples"],
        update_interval_hours=_finite_float(raw, "update_interval_hours"),
        prior_alpha=raw["prior_alpha"],
        prior_beta=raw["prior_beta"],
        max_escape_rate=_finite_float(raw, "max_escape_rate"),
        decision_probability=_finite_float(raw, "decision_probability"),
    )
    if type(pilot.min_samples) is not int or pilot.min_samples < _MIN_PILOT_SAMPLES:
        raise ValueError(f"pilot min_samples must be an integer >= {_MIN_PILOT_SAMPLES}")
    if pilot.update_interval_hours <= 0:
        raise ValueError("pilot update_interval_hours must be positive")
    for prior in (pilot.prior_alpha, pilot.prior_beta):
        if type(prior) is not int or prior < 1:
            raise ValueError("pilot priors must be integers >= 1")
    if not 0 < pilot.max_escape_rate < 1 or not 0.5 < pilot.decision_probability < 1:
        raise ValueError("pilot max_escape_rate must be in (0, 1) and decision_probability in (0.5, 1)")
    return pilot


def _precondition_gate(raw: Mapping[str, Any]) -> PreconditionGate:
    gate = PreconditionGate(
        issue_ref=str(raw.get("issue_ref") or ""),
        required_verdict=str(raw.get("required_verdict") or "PASS"),
        recorded_verdict=str(raw.get("recorded_verdict") or ""),
        recorded_by=str(raw.get("recorded_by") or ""),
        recorded_head_sha=str(raw.get("recorded_head_sha") or ""),
        recorded_at=str(raw.get("recorded_at") or ""),
        evidence_ref=str(raw.get("evidence_ref") or ""),
    )
    if not gate.issue_ref:
        raise ValueError("precondition_gate.issue_ref is required")
    return gate


def _sequential_stop(raw: Mapping[str, Any]) -> SequentialStopConfig:
    stop = SequentialStopConfig(
        alert_escape_rate=float(raw.get("alert_escape_rate", 0.2)),
        credible_interval=float(raw.get("credible_interval", 0.95)),
    )
    if not 0 < stop.alert_escape_rate < 1 or not 0.5 < stop.credible_interval < 1:
        raise ValueError("sequential_stop alert_escape_rate must be in (0, 1) and credible_interval in (0.5, 1)")
    return stop


def parse_playbook(raw: Mapping[str, Any]) -> PlaybookConfig:
    """Validate a playbook document. Post: high is never weaker than normal."""
    if type(raw.get("enabled")) is not bool:
        raise ValueError("enabled must be a boolean")
    normal, high = _tier(raw["tiers"], NORMAL), _tier(raw["tiers"], HIGH)
    if high.review_passes < 2 or high.post_fix_green_ci_merge:
        raise ValueError("high tier must require >= 2 provider families and re-review every fix")
    if high.review_passes < normal.review_passes:
        raise ValueError("high tier cannot require fewer passes than normal")
    classes = {}
    for name, spec in raw["risk_classes"].items():
        required = spec.get("required_families", 2)
        if type(required) is not int or required < 1:
            raise ValueError(f"risk class {name} required_families must be an integer >= 1")
        classes[name] = RiskClass(
            paths=tuple(p.casefold() for p in _strs(spec, "paths")),
            paths_only_in=_strs(spec, "paths_only_in"),
            labels=_strs(spec, "labels"),
            repos=_strs(spec, "repos"),
            repo_prefixes=_strs(spec, "repo_prefixes"),
            required_families=required,
        )
    if missing := REQUIRED_CLASSES - classes.keys():
        raise ValueError(f"risk_classes missing {sorted(missing)}")
    allow_same_provider = raw.get("allow_same_provider_fallback_standard", False)
    if type(allow_same_provider) is not bool:
        raise ValueError("allow_same_provider_fallback_standard must be a boolean")
    if allow_same_provider:
        raise ValueError("allow_same_provider_fallback_standard cannot be true: self-review fallback is forbidden")
    return PlaybookConfig(
        enabled=raw["enabled"],
        normal=normal,
        high=high,
        risk_classes=classes,
        pilot=_pilot(raw["pilot"]),
        precondition_gate=_precondition_gate(raw["precondition_gate"]),
        allow_same_provider_fallback_standard=allow_same_provider,
        sequential_stop=_sequential_stop(raw.get("sequential_stop", {})),
    )


def validate_playbook_activation(playbook: PlaybookConfig) -> None:
    """Design-by-Contract guard for ``enabled: true`` (no-op while shadow-only).

    Post: raises :class:`PlaybookActivationError` unconditionally if
    ``allow_same_provider_fallback_standard`` is enabled, and when enabled unless
    the #4897 retest is recorded in machine-readable form: PASS, recorded by Barb
    or Bob, against a full lowercase 40-hex head SHA, at a timezone-aware ISO-8601
    timestamp, with a non-blank PR/comment/run URL or docket ID as evidence.
    """
    if playbook.allow_same_provider_fallback_standard:
        raise PlaybookActivationError(
            "allow_same_provider_fallback_standard must be false: self-review fallback is forbidden"
        )
    if not playbook.enabled:
        return
    gate = playbook.precondition_gate
    if gate.issue_ref.strip() != _REQUIRED_GATE_ISSUE:
        raise PlaybookActivationError(f"precondition_gate.issue_ref must be {_REQUIRED_GATE_ISSUE}")
    if gate.required_verdict.strip().upper() != "PASS" or gate.recorded_verdict.strip().upper() != "PASS":
        raise PlaybookActivationError(f"precondition_gate for {_REQUIRED_GATE_ISSUE} needs a recorded PASS verdict")
    if gate.recorded_by.strip().casefold() not in _ALLOWED_RECORDERS:
        raise PlaybookActivationError("precondition_gate.recorded_by must be barb or bob")
    if not is_canonical_head_sha(gate.recorded_head_sha.strip(), min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS):
        raise PlaybookActivationError("precondition_gate.recorded_head_sha must be a full lowercase 40-hex sha")
    try:
        recorded_at = datetime.fromisoformat(gate.recorded_at.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise PlaybookActivationError("precondition_gate.recorded_at must be ISO-8601") from exc
    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise PlaybookActivationError("precondition_gate.recorded_at must be timezone-aware")
    if not _EVIDENCE_RE.fullmatch(gate.evidence_ref.strip()):
        raise PlaybookActivationError("precondition_gate.evidence_ref must be a PR/comment/run URL or docket ID")


def load_playbook(path: Path = DEFAULT_PLAYBOOK_PATH) -> PlaybookConfig:
    playbook = parse_playbook(json.loads(path.read_text(encoding="utf-8")))
    validate_playbook_activation(playbook)
    return playbook


def classify_risk(
    cfg: PlaybookConfig,
    repo: str,
    paths: tuple[str, ...] | None,
    labels: Iterable[str],
    *,
    files_complete: bool = True,
) -> RiskAssessment:
    """Risk tier for a PR; the highest matched class sets the family requirement.

    ``paths=None`` or ``files_complete=False`` (file list unknown/truncated)
    fails closed to high risk with a two-family requirement.
    """
    if paths is None or not files_complete:
        return RiskAssessment(HIGH, ("paths-unavailable",), required_families=2)
    folded = frozenset(label.strip().casefold() for label in labels)
    hits = tuple(name for name, rc in cfg.risk_classes.items() if rc.matches(repo, paths, folded))
    required = max((cfg.risk_classes[name].required_families for name in hits), default=1)
    return RiskAssessment(HIGH if hits else NORMAL, hits, required_families=required)


def merge_requirement(
    cfg: PlaybookConfig,
    risk: RiskAssessment,
    *,
    approved_providers: Iterable[str],
    fixed_after_review: bool,
    checks_green: bool,
    author_provider: str = "",
    author_model: str = "",
) -> PlaybookDecision:
    """Requirement for this head; unknown providers count 0, a family counts once.

    When ``author_provider`` or ``author_model`` is supplied, approvals from the
    author's vendor family are excluded (and an unattributable non-empty author
    fails closed to zero eligible approvals) (#5368).
    """
    policy = cfg.tier(risk.tier)
    families = {PROVIDER_FAMILY[p] for p in approved_providers if p in PROVIDER_FAMILY}
    if author_provider or author_model:
        author_family = _resolved_family(author_provider, author_model)
        if author_family:
            families.discard(author_family)
        else:
            families = set()
    if fixed_after_review and policy.post_fix_green_ci_merge:
        if not checks_green:
            return PlaybookDecision("wait", "checks_not_green")
        return PlaybookDecision("merge", f"{risk.tier}_post_fix_green_ci")
    required = policy.review_passes if risk.tier == NORMAL else max(policy.review_passes, risk.required_families)
    needed = required - len(families)
    if needed > 0:
        return PlaybookDecision("review", f"{risk.tier}_needs_review", needed)
    if not checks_green:
        return PlaybookDecision("wait", "checks_not_green")
    return PlaybookDecision("merge", "normal_one_pass" if risk.tier == NORMAL else "high_two_provider")
