"""Precondition gate and risk-tier contracts for the review playbook (#4888)."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from staff.review_arm.playbook import (
    HIGH,
    NORMAL,
    PlaybookActivationError,
    PreconditionGate,
    classify_risk,
    load_playbook,
    validate_playbook_activation,
)

pytestmark = pytest.mark.unit

_CONFIG = Path(__file__).resolve().parents[2] / "config" / "review_playbook.json"
_GOOD_SHA = "a" * 40


def _cfg():
    return load_playbook(_CONFIG)


def _gate(**overrides: str) -> PreconditionGate:
    values = {
        "issue_ref": "#4897",
        "required_verdict": "PASS",
        "recorded_verdict": "PASS",
        "recorded_by": "barb",
        "recorded_head_sha": _GOOD_SHA,
        "recorded_at": "2026-12-10T12:00:00+00:00",
        "evidence_ref": "https://github.com/D-sorganization/Runner_Dashboard/issues/4897#issuecomment-1",
    }
    values.update(overrides)
    return PreconditionGate(**values)


def test_enabled_true_without_4897_retest_raises_activation_error() -> None:
    cfg = replace(_cfg(), enabled=True)
    with pytest.raises(PlaybookActivationError, match="4897"):
        validate_playbook_activation(cfg)


def test_enabled_false_accepts_empty_gate() -> None:
    # The bundled config is shadow-only: the #4897 receipt is still empty.
    assert _cfg().enabled is False
    validate_playbook_activation(_cfg())


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("recorded_verdict", "FAIL"),
        ("recorded_by", "unknown-bot"),
        ("recorded_head_sha", "abc123"),
        ("recorded_at", "not-a-time"),
        ("recorded_at", "2026-12-10T12:00:00"),  # naive: no timezone
        ("evidence_ref", " "),
        ("issue_ref", "#4887"),
    ],
)
def test_enabled_true_rejects_unauthorized_recorder_or_bad_receipt(field: str, value: str) -> None:
    cfg = replace(_cfg(), enabled=True, precondition_gate=_gate(**{field: value}))
    with pytest.raises(PlaybookActivationError):
        validate_playbook_activation(cfg)


def test_enabled_true_requires_full_lowercase_hex_sha() -> None:
    cfg = replace(_cfg(), enabled=True, precondition_gate=_gate(recorded_head_sha="A" * 40))
    with pytest.raises(PlaybookActivationError, match="sha"):
        validate_playbook_activation(cfg)


def test_enabled_true_accepts_barb_or_bob_pass_receipt() -> None:
    for who in ("barb", "BOB"):
        cfg = replace(_cfg(), enabled=True, precondition_gate=_gate(recorded_by=who))
        validate_playbook_activation(cfg)


def test_classify_risk_escalates_to_highest_matched_class_and_incomplete_files() -> None:
    cfg = _cfg()
    mixed = classify_risk(cfg, "Runner_Dashboard", ("docs/readme.md", "backend/auth/tokens.py"), ())
    assert mixed.tier == HIGH and "security" in mixed.classes and mixed.required_families == 2

    incomplete = classify_risk(cfg, "Runner_Dashboard", ("frontend/src/App.tsx",), (), files_complete=False)
    assert incomplete.tier == HIGH and incomplete.required_families == 2

    normal = classify_risk(cfg, "Runner_Dashboard", ("frontend/src/App.tsx",), ())
    assert normal.tier == NORMAL and normal.required_families == 1


def test_config_keeps_canonical_driver_on_hold() -> None:
    raw = json.loads(_CONFIG.read_text(encoding="utf-8"))
    assert raw["enabled"] is False
    assert raw["precondition_gate"]["recorded_verdict"] == ""
    assert raw["precondition_gate"]["issue_ref"] == "#4897"
    assert raw["allow_same_provider_fallback_standard"] is False
    assert all(spec["required_families"] >= 1 for spec in raw["risk_classes"].values())
