"""Issue #5695: per-rule blocked-run/token attribution for the lane-blocking inventory."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest
from staff.blocking_rules_inventory import (
    INVENTORY,
    UNATTRIBUTED,
    BlockingRule,
    RuleAttribution,
    apply_measured_costs,
    attribute_blocked,
    validate_inventory,
)


def _row(rule_id: Any, status: str, tokens: Any, **extra: Any) -> dict[str, Any]:
    return {"rule_id": rule_id, "status": status, "tokens": tokens, **extra}


def test_fleet_guard_hooks_enforcement_names_installed_hook_shims():
    # PR #5694 review (folded into #5695): the hooks are global core.hooksPath
    # shims installed by `fleet-guard install`, not by the fleet gh wrapper.
    by_id = {rule.rule_id: rule for rule in INVENTORY}
    text = by_id["fleet-guard-hooks"].enforcement.lower()
    assert "fleet-guard install" in text
    assert "core.hookspath" in text
    assert "repository_management" in text
    assert "shared_scripts/fleet_guard" in text
    assert "fleet gh wrapper" not in text
    assert "fleet-gh wrapper" not in text


def test_attribute_blocked_sums_blocked_runs_and_tokens_per_rule():
    records = [
        _row("required-ci", "blocked: unit tests red", 1000),
        _row("required-ci", "blocked", 500),
        _row("required-ci", "succeeded", 300),
        {"rule_id": "wip-cap", "outcome": "blocked_over_cap", "total_tokens": 200},
        {"rule_id": "reviewer-family-separation", "result": "completed", "input_tokens": 30, "output_tokens": 20},
    ]
    by_rule = attribute_blocked(records)
    assert set(by_rule) == {rule.rule_id for rule in INVENTORY} | {UNATTRIBUTED}
    assert by_rule["required-ci"] == RuleAttribution("required-ci", 2, 1500, 3, 1800)
    assert by_rule["wip-cap"] == RuleAttribution("wip-cap", 1, 200, 1, 200)
    assert by_rule["reviewer-family-separation"] == RuleAttribution("reviewer-family-separation", 0, 0, 1, 50)
    assert by_rule["drain-directive"] == RuleAttribution("drain-directive", 0, 0, 0, 0)
    assert by_rule[UNATTRIBUTED] == RuleAttribution(UNATTRIBUTED, 0, 0, 0, 0)


def test_attribute_blocked_keeps_unmapped_rows_in_the_unattributed_bucket():
    records = [
        _row(UNATTRIBUTED, "blocked: identity need", 400),
        _row(UNATTRIBUTED, "succeeded", 100),
        _row("required-ci", "blocked", 10),
    ]
    by_rule = attribute_blocked(records)
    assert by_rule[UNATTRIBUTED] == RuleAttribution(UNATTRIBUTED, 1, 400, 2, 500)
    assert by_rule["required-ci"].blocked_runs == 1
    assert by_rule["required-ci"].blocked_tokens == 10


def test_attribute_blocked_empty_records_is_a_measured_zero_window():
    by_rule = attribute_blocked([])
    assert set(by_rule) == {rule.rule_id for rule in INVENTORY} | {UNATTRIBUTED}
    for row in by_rule.values():
        assert isinstance(row, RuleAttribution)
        assert (row.blocked_runs, row.blocked_tokens, row.total_runs, row.total_tokens) == (0, 0, 0, 0)


def test_rule_attribution_cost_basis_names_rule_counts_and_totals():
    row = RuleAttribution("required-ci", 2, 1500, 3, 1800)
    text = row.as_cost_basis()
    assert text.startswith("measured")
    assert "unmeasured" not in text.lower()
    assert "2 blocked runs" in text
    assert "1500 blocked tokens" in text
    assert "3 runs" in text
    assert "1800 tokens" in text
    assert "required-ci" in text


def test_measured_zero_is_rendered_as_measured_not_unmeasured():
    text = RuleAttribution("drain-directive", 0, 0, 0, 0).as_cost_basis()
    assert text.startswith("measured")
    assert "unmeasured" not in text.lower()
    assert "0 blocked runs" in text
    assert "0 blocked tokens" in text
    assert "drain-directive" in text


def test_apply_measured_costs_replaces_unmeasured_basis_for_every_rule():
    records = [
        _row("required-ci", "blocked", 1000),
        _row("reviewer-family-separation", "blocked", 250),
        _row(UNATTRIBUTED, "blocked", 75),
    ]
    attribution = attribute_blocked(records)
    measured = apply_measured_costs(attribution)
    assert isinstance(measured, tuple)
    assert validate_inventory(measured) is measured
    assert [rule.rule_id for rule in measured] == [rule.rule_id for rule in INVENTORY]
    by_id = {rule.rule_id: rule for rule in measured}
    for rule in INVENTORY:
        cost_basis = by_id[rule.rule_id].cost_basis
        assert cost_basis == attribution[rule.rule_id].as_cost_basis()
        assert "unmeasured" not in cost_basis.lower()
        assert "measured" in cost_basis.lower()
    assert by_id["required-ci"].cost_basis == RuleAttribution("required-ci", 1, 1000, 1, 1000).as_cost_basis()
    assert (
        by_id["reviewer-family-separation"].cost_basis
        == RuleAttribution("reviewer-family-separation", 1, 250, 1, 250).as_cost_basis()
    )
    # Rules with no attributed blocked runs still get a measured zero figure, not "unmeasured".
    assert "0 blocked runs" in by_id["drain-directive"].cost_basis


def test_apply_measured_costs_preserves_verdicts_and_other_fields():
    measured = apply_measured_costs(attribute_blocked([]))
    for old, new in zip(INVENTORY, measured, strict=True):
        assert isinstance(new, BlockingRule)
        assert new.rule_id == old.rule_id
        assert new.name == old.name
        assert new.protects == old.protects
        assert new.verdict == old.verdict
        assert new.enforcement == old.enforcement
        assert new.rationale == old.rationale
        assert new.cost_basis == RuleAttribution(old.rule_id, 0, 0, 0, 0).as_cost_basis()
    # The module-level INVENTORY is never mutated in place.
    assert all("unmeasured" in rule.cost_basis.lower() for rule in INVENTORY)


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("blocked_runs", True, TypeError),
        ("blocked_tokens", False, TypeError),
        ("blocked_runs", float("nan"), TypeError),
        ("blocked_tokens", float("inf"), TypeError),
        ("total_runs", float("-inf"), TypeError),
        ("total_tokens", 1.5, TypeError),
        ("blocked_runs", "2", TypeError),
        ("blocked_runs", None, TypeError),
        ("blocked_runs", -1, ValueError),
        ("blocked_tokens", -5, ValueError),
        ("total_runs", -1, ValueError),
    ],
)
def test_rule_attribution_rejects_bad_counts(field: str, value: Any, error: type[Exception]) -> None:
    kwargs: dict[str, Any] = {
        "rule_id": "required-ci",
        "blocked_runs": 1,
        "blocked_tokens": 10,
        "total_runs": 2,
        "total_tokens": 20,
    }
    kwargs[field] = value
    with pytest.raises(error):
        RuleAttribution(**kwargs)


def test_rule_attribution_rejects_blocked_exceeding_totals():
    with pytest.raises(ValueError):
        RuleAttribution("required-ci", 3, 0, 2, 0)
    with pytest.raises(ValueError):
        RuleAttribution("required-ci", 0, 30, 0, 20)


@pytest.mark.parametrize("rule_id", ["", "   ", None, 123, True])
def test_rule_attribution_rejects_bad_rule_id(rule_id: Any) -> None:
    with pytest.raises(ValueError):
        RuleAttribution(rule_id, 0, 0, 0, 0)


@pytest.mark.parametrize("records", [None, "not-a-sequence", b"bytes", 42, {"rule_id": "required-ci"}])
def test_attribute_blocked_rejects_non_sequence_records(records: Any) -> None:
    with pytest.raises(TypeError):
        attribute_blocked(records)


def test_attribute_blocked_rejects_bad_rows_and_unknown_rule_ids():
    with pytest.raises(TypeError):
        attribute_blocked(["not-a-mapping"])
    with pytest.raises(ValueError):
        attribute_blocked([{"status": "blocked", "tokens": 1}])
    with pytest.raises(ValueError):
        attribute_blocked([_row("not-an-inventoried-rule", "blocked", 1)])
    with pytest.raises(ValueError):
        attribute_blocked([_row("", "blocked", 1)])
    with pytest.raises(ValueError):
        attribute_blocked([_row(123, "blocked", 1)])
    with pytest.raises(ValueError):
        attribute_blocked([_row("required-ci", "blocked", -1)])
    with pytest.raises(TypeError):
        attribute_blocked([_row("required-ci", "blocked", True)])
    with pytest.raises(TypeError):
        attribute_blocked([_row("required-ci", "blocked", float("nan"))])
    with pytest.raises(ValueError):
        attribute_blocked([{"rule_id": "required-ci", "tokens": 1}])


def test_attribute_blocked_rejects_invalid_inventory():
    with pytest.raises(ValueError):
        attribute_blocked([], ())
    with pytest.raises(ValueError):
        attribute_blocked([], (*INVENTORY, INVENTORY[0]))


def test_apply_measured_costs_rejects_bad_attribution():
    good = attribute_blocked([])
    with pytest.raises(TypeError):
        apply_measured_costs([("required-ci", good["required-ci"])])
    missing = dict(good)
    missing.pop("required-ci")
    with pytest.raises(ValueError):
        apply_measured_costs(missing)
    no_unattributed = {key: value for key, value in good.items() if key != UNATTRIBUTED}
    with pytest.raises(ValueError):
        apply_measured_costs(no_unattributed)
    unknown = {**good, "extra-rule": RuleAttribution("extra-rule", 0, 0, 0, 0)}
    with pytest.raises(ValueError):
        apply_measured_costs(unknown)
    wrong_type: Mapping[str, Any] = {**good, "required-ci": {"blocked_runs": 1}}
    with pytest.raises(TypeError):
        apply_measured_costs(wrong_type)
    mismatched = {**good, "required-ci": RuleAttribution("wip-cap", 0, 0, 0, 0)}
    with pytest.raises(ValueError):
        apply_measured_costs(mismatched)
    with pytest.raises(ValueError):
        apply_measured_costs(good, ())
    with pytest.raises(ValueError):
        apply_measured_costs(good, (*INVENTORY, INVENTORY[0]))
