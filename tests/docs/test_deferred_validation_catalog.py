"""Deferred-validation catalog contract for Runner_Dashboard (#2511, #3249, #4312, #4975, #5173)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CATALOG = _REPO_ROOT / "docs" / "planning" / "deferred-validation.json"
_PLANNING_README = _REPO_ROOT / "docs" / "planning" / "README.md"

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


def test_deferred_validation_catalog_lists_private_mode_owner_signoff() -> None:
    data = json.loads(_CATALOG.read_text(encoding="utf-8"))
    ids = {row["id"] for row in data["records"]}
    assert "DV-#3249" in ids
    row = _record("DV-#3249")
    assert row["origin_issue_url"] == "https://github.com/D-sorganization/Runner_Dashboard/issues/3249"
    assert row["origin_state"] == "open"
    assert row["disposition"] == "migrate"
    assert row["retained_issue_url"] is None
    assert row["validation_state"] in _VALIDATION_STATES
    assert row["validation_state"] == "blocked_external"
    assert row["blocked_on"] and set(row["blocked_on"]) <= _EXTERNAL_BLOCKERS
    assert {"specialized_hardware", "human_trial"} <= set(row["blocked_on"])
    assert row["discovery"] in _DISCOVERY_MODES
    assert row["reviewed_by"] is None
    assert row["reviewed_on"] is None
    assert row["record_url"] is None
    assert len(row["justification"].strip()) >= 40
    assert row["resource_prerequisites"] and all(s.strip() for s in row["resource_prerequisites"])
    assert row["reopen_criteria"] and all(s.strip() for s in row["reopen_criteria"])
    criteria_joined = " ".join(row["acceptance_criteria"])
    assert "Example Corp" in criteria_joined
    assert "private CI pool" in criteria_joined
    assert "signs off" in criteria_joined
    expected_evidence = {
        "https://github.com/D-sorganization/Runner_Dashboard/issues/3249",
        "backend/private_mode_dry_run.py",
        "backend/ci/private_required_check.py",
        "docs/adr/0009-private-mode-classification-levels.md",
        "docs/architecture/private-mode-policy-schema.md",
        "docs/architecture/private-mode-threat-model.md",
    }
    assert expected_evidence <= set(row["evidence"])
    for ref in row["evidence"]:
        if not ref.startswith("https://"):
            assert (_REPO_ROOT / ref).is_file(), f"Missing repo evidence path: {ref}"


def test_deferred_validation_readme_lists_private_mode_record() -> None:
    readme = _PLANNING_README.read_text(encoding="utf-8")
    assert "| DV-#3249 |" in readme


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
    from backend.rd_prompt_canary import KNOWN_RECEIPT_FIELDS

    row = _record("DV-#4975")
    criteria = " ".join(row["acceptance_criteria"])
    assert "rd_prompt_canary.v1" in criteria
    assert "codex_desktop" in criteria
    assert "rd-prompt" in criteria
    assert "is_recorded_rd_prompt_canary_satisfied" in criteria
    for field in sorted(KNOWN_RECEIPT_FIELDS):
        assert field in criteria, f"acceptance criteria omit receipt field {field!r}"
    for field in ("blocked_on", "evidence", "resource_prerequisites", "acceptance_criteria", "reopen_criteria"):
        assert row[field], f"{field} must not be empty"


def test_canary_deferral_evidence_is_checkable() -> None:
    """Evidence must be a URL or a repo path that still resolves (#2613 validator rule)."""
    row = _record("DV-#4975")
    for entry in row["evidence"]:
        if entry.startswith("https://"):
            continue
        assert (_REPO_ROOT / entry).is_file(), f"evidence path no longer exists: {entry}"
