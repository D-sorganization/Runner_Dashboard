"""Brother playbook core and Bayesian pilot tracker (#4888 slice 2, th_eec9aa9e4b40)."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from staff.review_arm.playbook import (
    HIGH,
    NORMAL,
    PlaybookConfig,
    RiskAssessment,
    classify_risk,
    load_playbook,
    merge_requirement,
)
from staff.review_arm.sequential_stop import SequentialStopTracker, beta_cdf

pytestmark = pytest.mark.unit

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"
T0 = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cfg() -> PlaybookConfig:
    return load_playbook(_CONFIG)


def test_bundled_config_is_shadow_only_and_matches_brief(cfg: PlaybookConfig) -> None:
    assert cfg.enabled is False  # Tier 1 post-merge review is still held (RD#4887 veto retest).
    assert cfg.normal.review_passes == 1 and cfg.normal.post_fix_green_ci_merge is True
    assert cfg.high.review_passes == 2 and cfg.high.post_fix_green_ci_merge is False
    assert set(cfg.risk_classes) == {"security", "ci", "merge-gate", "scientific-core", "private-plant"}
    assert cfg.pilot.min_samples == 25 and cfg.pilot.update_interval_hours == 6


@pytest.mark.parametrize(
    ("section", "key", "value", "match"),
    [
        ("tiers", "high", {"review_passes": 1, "post_fix_green_ci_merge": False}, "high"),
        ("pilot", "min_samples", 10, "min_samples"),
    ],
)
def test_load_rejects_weakened_config(tmp_path: Path, section: str, key: str, value: object, match: str) -> None:
    raw = json.loads(_CONFIG.read_text(encoding="utf-8"))
    raw[section][key] = value
    bad = tmp_path / "p.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match=match):
        load_playbook(bad)


def test_plain_frontend_change_is_normal(cfg: PlaybookConfig) -> None:
    risk = classify_risk(cfg, "Runner_Dashboard", ("frontend/src/App.tsx", "docs/x.md"), ())
    assert risk.tier == NORMAL and risk.classes == ()


@pytest.mark.parametrize(
    ("repo", "path", "label", "expected"),
    [
        ("Runner_Dashboard", ".github/workflows/ci.yml", "", "ci"),
        ("Runner_Dashboard", "backend/staff/review_arm/policy.py", "", "merge-gate"),
        ("Runner_Dashboard", "scripts/automerge_guard.py", "", "merge-gate"),
        ("Runner_Dashboard", "backend/auth/tokens.py", "", "security"),
        ("Runner_Dashboard", "README.md", "security", "security"),
        ("UpstreamDrift", "src/physics/integrator.py", "", "scientific-core"),
        ("Gasification_Model", "README.md", "", "private-plant"),
        ("SBIR_Phase2", "README.md", "", "private-plant"),
    ],
)
def test_high_risk_classes(cfg: PlaybookConfig, repo: str, path: str, label: str, expected: str) -> None:
    risk = classify_risk(cfg, repo, (path,), (label,) if label else ())
    assert risk.tier == HIGH and expected in risk.classes


def test_unknown_paths_fail_closed_to_high(cfg: PlaybookConfig) -> None:
    risk = classify_risk(cfg, "Runner_Dashboard", None, ())
    assert risk.tier == HIGH and risk.classes == ("paths-unavailable",)


@pytest.mark.parametrize(
    ("repo", "path", "expected"),
    [
        ("gasification_model", "README.md", "private-plant"),
        ("SBIR_phase2", "README.md", "private-plant"),
        ("upstreamdrift", "src/physics/integrator.py", "scientific-core"),
        ("UPSTREAMDRIFT", "src/physics/integrator.py", "scientific-core"),
    ],
)
def test_repo_matching_is_case_insensitive(cfg: PlaybookConfig, repo: str, path: str, expected: str) -> None:
    # GitHub repo names are case-insensitive; a differently-cased repo string must
    # not silently downgrade a high-risk class to the normal tier.
    risk = classify_risk(cfg, repo, (path,), ())
    assert risk.tier == HIGH and expected in risk.classes


def test_unknown_tier_fails_closed_instead_of_defaulting_to_normal(cfg: PlaybookConfig) -> None:
    with pytest.raises(ValueError, match="unknown tier"):
        cfg.tier("bogus")
    with pytest.raises(ValueError, match="unknown tier"):
        merge_requirement(
            cfg,
            RiskAssessment("bogus", ()),
            approved_providers=("codex",),
            fixed_after_review=False,
            checks_green=True,
        )


@pytest.mark.parametrize("value", ["6", True, float("nan"), float("inf")])
def test_pilot_rejects_non_numeric_or_non_finite_interval(tmp_path: Path, value: object) -> None:
    raw = json.loads(_CONFIG.read_text(encoding="utf-8"))
    raw["pilot"]["update_interval_hours"] = value
    bad = tmp_path / "p.json"
    bad.write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(ValueError, match="update_interval_hours"):
        load_playbook(bad)


_FRONTEND = ("frontend/a.tsx",)
_CI = (".github/workflows/ci.yml",)


@pytest.mark.parametrize(
    ("paths", "approved", "fixed", "green", "expected"),
    [
        (_FRONTEND, ("codex",), False, True, ("merge", "normal_one_pass", 0)),
        (_FRONTEND, (), True, True, ("merge", "normal_post_fix_green_ci", 0)),  # no re-review
        (_FRONTEND, (), True, False, ("wait", "checks_not_green", 0)),
        (_FRONTEND, (), False, True, ("review", "normal_needs_review", 1)),
        (_FRONTEND, ("mystery",), False, True, ("review", "normal_needs_review", 1)),
        (_CI, ("codex",), False, True, ("review", "high_needs_review", 1)),
        (_CI, ("codex", "codex"), False, True, ("review", "high_needs_review", 1)),  # same family once
        (_CI, ("codex", "claude"), False, True, ("merge", "high_two_provider", 0)),
        (_CI, ("codex", "claude"), False, False, ("wait", "checks_not_green", 0)),
        (_CI, (), True, True, ("review", "high_needs_review", 2)),  # a fix never merges on green CI alone
    ],
)
def test_merge_requirement(
    cfg: PlaybookConfig,
    paths: tuple[str, ...],
    approved: tuple[str, ...],
    fixed: bool,
    green: bool,
    expected: tuple[str, str, int],
) -> None:
    risk = classify_risk(cfg, "Runner_Dashboard", paths, ())
    d = merge_requirement(cfg, risk, approved_providers=approved, fixed_after_review=fixed, checks_green=green)
    assert (d.action, d.reason, d.needed) == expected


def test_beta_cdf_matches_known_values() -> None:
    assert beta_cdf(0.5, 1, 1) == pytest.approx(0.5)
    assert beta_cdf(0.3, 2, 1) == pytest.approx(0.09)  # x**2
    assert beta_cdf(0.3, 1, 2) == pytest.approx(1 - 0.7**2)
    assert beta_cdf(0.0, 3, 4) == 0.0 and beta_cdf(1.0, 3, 4) == 1.0


def _tracker(cfg: PlaybookConfig) -> SequentialStopTracker:
    return SequentialStopTracker(cfg.pilot, last_update=T0)


@pytest.mark.parametrize(
    ("n", "defect_at", "expected"),
    [
        (24, set(), "insufficient_data"),  # never stop before n >= 25, even when clean
        (60, set(), "stop_adopt"),
        (30, set(range(0, 30, 3)), "stop_revert"),
        (25, {0, 12}, "continue"),
    ],
)
def test_sequential_verdict(cfg: PlaybookConfig, n: int, defect_at: set[int], expected: str) -> None:
    t = _tracker(cfg)
    for i in range(n):
        t.record(escaped_defect=i in defect_at, observed_at=T0 + timedelta(minutes=i))
    t.maybe_update(T0 + timedelta(hours=6))
    assert t.n == n and t.verdict() == expected


def test_posterior_only_folds_every_six_hours(cfg: PlaybookConfig) -> None:
    t = _tracker(cfg)
    t.record(escaped_defect=True, observed_at=T0 + timedelta(minutes=5))
    assert t.maybe_update(T0 + timedelta(hours=5, minutes=59)) is False
    assert t.n == 0 and t.pending == 1
    assert t.maybe_update(T0 + timedelta(hours=6)) is True
    assert (t.n, t.defects, t.pending) == (1, 1, 0)
    t.record(escaped_defect=False, observed_at=T0 + timedelta(hours=6, minutes=1))
    assert t.maybe_update(T0 + timedelta(hours=11)) is False


def test_record_rejects_time_travel(cfg: PlaybookConfig) -> None:
    t = _tracker(cfg)
    with pytest.raises(ValueError):
        t.record(escaped_defect=False, observed_at=T0 - timedelta(seconds=1))


def test_snapshot_reports_posterior(cfg: PlaybookConfig) -> None:
    t = _tracker(cfg)
    t.record(escaped_defect=True, observed_at=T0 + timedelta(minutes=1))
    t.maybe_update(T0 + timedelta(hours=6))
    snap = t.snapshot()
    assert (snap["n"], snap["defects"], snap["verdict"]) == (1, 1, "insufficient_data")
    assert 0.0 < snap["p_rate_above_threshold"] < 1.0


def test_large_pilot_history_stays_finite(cfg: PlaybookConfig) -> None:
    for n, defects in ((1100, 110), (20000, 2000)):
        t = _tracker(cfg)
        for i in range(n):
            t.record(escaped_defect=i < defects, observed_at=T0 + timedelta(seconds=i))
        assert t.maybe_update(T0 + timedelta(hours=6)) is True
        p = t.p_rate_above_threshold()
        assert math.isfinite(p) and 0.0 <= p <= 1.0
        verdict = t.verdict()
        snap = t.snapshot()
        assert verdict in {"stop_revert", "stop_adopt", "continue"}
        assert snap["p_rate_above_threshold"] == p and snap["verdict"] == verdict
