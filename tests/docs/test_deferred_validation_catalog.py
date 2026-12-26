"""Deferred-validation catalog contract for Runner_Dashboard (#2511, #4312, #4975)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_CATALOG = Path(__file__).resolve().parents[2] / "docs" / "planning" / "deferred-validation.json"

# Mirrors the closed sets in Repository_Management/shared_scripts/deferred_validation.py, which is
# the fleet validator for this catalog. The enum is deliberately closed and has no "complete"
# member: a free-form value is not a lint nit, it drops the record from the deferred-validation
# program's authority, so the deferral silently disappears from fleet reporting.
_VALIDATION_STATES = frozenset({"not_started", "blocked_external"})
_EXTERNAL_BLOCKERS = frozenset(
    {
        "physical_measurement",
        "laboratory_access",
        "field_data_collection",
        "specialized_hardware",
        "human_trial",
        "external_funding",
        "third_party_service",
    }
)
_DISCOVERY_MODES = frozenset({"keyword_match", "manual_review", "board_referral"})


def _record(record_id: str) -> dict[str, Any]:
    data = json.loads(_CATALOG.read_text(encoding="utf-8"))
    return next(row for row in data["records"] if row["id"] == record_id)


def test_barb_failover_record_uses_fleet_deferred_validation_enums() -> None:
    row = _record("DV-#5173")
    assert row["validation_state"] in _VALIDATION_STATES
    assert row["blocked_on"] and set(row["blocked_on"]) <= _EXTERNAL_BLOCKERS
    assert row["discovery"] in _DISCOVERY_MODES


def test_deferred_validation_catalog_lists_fleet_decision_live_run() -> None:
    data = json.loads(_CATALOG.read_text(encoding="utf-8"))
    ids = {row["id"] for row in data["records"]}
    assert "DV-#2511" in ids
    row = next(r for r in data["records"] if r["id"] == "DV-#2511")
    assert row["origin_issue_url"].endswith("/issues/2511")
    assert "fleet-decision" in row["acceptance_criteria"][0]


def test_deferred_validation_catalog_lists_resource_shaping_trial() -> None:
    data = json.loads(_CATALOG.read_text(encoding="utf-8"))
    ids = {row["id"] for row in data["records"]}
    assert "DV-#4312" in ids
    row = next(r for r in data["records"] if r["id"] == "DV-#4312")
    assert row["origin_issue_url"].endswith("/issues/4312")
    assert row["validation_state"] == "blocked_external"
    assert "go/no-go" in row["acceptance_criteria"][0]
    assert "docs/runbooks/resource-shaping-trial.md" in row["evidence"]


def test_deferred_validation_catalog_lists_native_desktop_canary_receipt() -> None:
    """#4975's only remaining acceptance is a human Desktop run, so it must be parked."""
    row = _record("DV-#4975")
    assert row["origin_issue_url"].endswith("/issues/4975")
    assert row["retained_issue_url"].endswith("/issues/4975")
    # The issue stays open: a deferral record parks the obligation, it never closes it.
    assert row["origin_state"] == "open"
    assert row["disposition"] == "retain"
    assert row["validation_state"] in _VALIDATION_STATES
    assert "human_trial" in row["blocked_on"]
    assert set(row["blocked_on"]) <= _EXTERNAL_BLOCKERS
    assert row["discovery"] in _DISCOVERY_MODES


def test_canary_deferral_criteria_name_the_validator_contract() -> None:
    """The parked criteria must track the real schema, not a paraphrase of it."""
    row = _record("DV-#4975")
    criteria = " ".join(row["acceptance_criteria"])
    assert "rd_prompt_canary.v1" in criteria
    assert "codex_desktop" in criteria
    assert "rd-prompt" in criteria
    assert "is_recorded_rd_prompt_canary_satisfied" in criteria
    for field in ("blocked_on", "evidence", "resource_prerequisites", "acceptance_criteria", "reopen_criteria"):
        assert row[field], f"{field} must not be empty"


def test_canary_deferral_evidence_is_checkable() -> None:
    """Evidence must be a URL or a repo path that still resolves (#2613 validator rule)."""
    repo_root = _CATALOG.resolve().parents[2]
    row = _record("DV-#4975")
    for entry in row["evidence"]:
        if entry.startswith("https://"):
            continue
        assert (repo_root / entry).is_file(), f"evidence path no longer exists: {entry}"
