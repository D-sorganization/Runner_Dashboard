"""Issue #5683: inventory of rules that block lanes, each keep / relax / remove."""

from __future__ import annotations

import pytest
from staff.blocking_rules_inventory import (
    INVENTORY,
    MANDATED_KEEP_IDS,
    BlockingRule,
    rules_by_verdict,
    summarize,
    validate_inventory,
)


def test_inventory_is_valid_and_covers_mandated_stays():
    assert validate_inventory(INVENTORY) is INVENTORY
    by_id = {rule.rule_id: rule for rule in INVENTORY}
    # Issue #5683: "Required CI, review and no admin merges stay."
    for rule_id in MANDATED_KEEP_IDS:
        assert by_id[rule_id].verdict == "keep", rule_id


def test_every_rule_states_what_it_protects_and_its_cost_basis():
    assert INVENTORY
    for rule in INVENTORY:
        assert rule.protects.strip()
        assert rule.cost_basis.strip()
        assert rule.enforcement.strip()
        assert rule.rationale.strip()
        assert rule.verdict in ("keep", "relax", "remove")


def test_inventory_names_the_blocking_categories_from_the_issue():
    text = " ".join(f"{r.rule_id} {r.name}" for r in INVENTORY).lower()
    for needle in ("reviewer", "hold", "hook", "lease", "wip"):
        assert needle in text, needle


def test_summarize_counts_by_verdict():
    summary = summarize(INVENTORY)
    assert summary["total"] == len(INVENTORY)
    assert summary["keep"] + summary["relax"] + summary["remove"] == summary["total"]


def test_every_rule_cost_basis_says_unmeasured_per_rule():
    # #5694 review finding 2: the fleet baseline is not a per-rule figure.
    for rule in INVENTORY:
        assert "unmeasured" in rule.cost_basis.lower(), rule.rule_id


def test_inventory_includes_drain_usage_limit_and_lane_open_pr_cap():
    # #5694 review finding 3: these blocking rules were missing.
    by_id = {rule.rule_id: rule for rule in INVENTORY}
    assert {"drain-directive", "usage-limit-stop", "lane-open-pr-cap-5"} <= set(by_id)
    assert "check_drain_gate_for_pr_create" in by_id["drain-directive"].enforcement
    assert "5" in by_id["lane-open-pr-cap-5"].enforcement


def test_wip_cap_entry_states_enforcement_truthfully():
    # #5694 review finding 1: staff wrapper enforces, installed fleet-gh does not.
    by_id = {rule.rule_id: rule for rule in INVENTORY}
    wip = by_id["wip-cap"]
    text = f"{wip.enforcement} {wip.rationale}".lower()
    assert "staff" in text
    assert "10" in text
    assert "fleet-gh" in text
    assert "enforc" in text


def test_reviewer_family_separation_reflects_current_merge_guard():
    # #5694 review finding 4: #5692/#5693 count same-family/same-model PASSes.
    by_id = {rule.rule_id: rule for rule in INVENTORY}
    entry = by_id["reviewer-family-separation"]
    text = f"{entry.enforcement} {entry.rationale}"
    assert "5692" in text and "5693" in text
    assert "family_quorum" in text
    assert "review_arm/policy" in text
    assert "authoring session" in text


def test_rules_by_verdict_groups_without_overlap():
    grouped = rules_by_verdict(INVENTORY)
    ids = [r.rule_id for group in grouped.values() for r in group]
    assert sorted(ids) == sorted(r.rule_id for r in INVENTORY)
    assert len(ids) == len(set(ids))


def test_rule_contract_rejects_bad_rows():
    with pytest.raises(ValueError):
        BlockingRule(
            rule_id="x",
            name="",
            protects="p",
            cost_basis="c",
            verdict="keep",
            enforcement="e",
            rationale="r",
        )
    with pytest.raises(ValueError):
        BlockingRule(
            rule_id="x",
            name="n",
            protects="p",
            cost_basis="c",
            verdict="maybe",
            enforcement="e",
            rationale="r",
        )


def test_validate_inventory_rejects_duplicate_ids_and_mandated_relax():
    rule = BlockingRule(
        rule_id="required-ci",
        name="Required CI",
        protects="broken code reaching main",
        cost_basis="lane ledger blocked runs (#5685)",
        verdict="relax",
        enforcement="branch protection",
        rationale="faster",
    )
    with pytest.raises(ValueError):
        validate_inventory((rule,))
    with pytest.raises(ValueError):
        validate_inventory((*INVENTORY, INVENTORY[0]))
