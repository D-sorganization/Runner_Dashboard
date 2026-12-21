"""Failing-first (RED) TDD suite for D-sorganization/Runner_Dashboard#3695.

Verify RED before implementation:
    python -O -m pytest -v tests/unit/test_role_manifest.py
"""

from __future__ import annotations

import ast
import math
import textwrap
from pathlib import Path

import pytest

import backend.staff.role_manifest as rm
from backend.staff.role_manifest import (
    REQUIRED_HOLD_GUARDS,
    BudgetThrottleError,
    FailoverExhaustedError,
    RoleManifest,
    RoleManifestError,
    parse_role_manifest,
    select_routed_provider,
)


def _valid_yaml(**overrides: str) -> str:
    fields = {
        "role_id": "pm-upstreamdrift",
        "scope": '["D-sorganization/UpstreamDrift"]',
        "cron": '"15 * * * *"',
        "reports_to": "barb",
        "failover_chain": '["codex-cli", "claude-cli", "gemini-cli"]',
        "allowed_tools": '["gh_read", "board_post", "privacy_redaction_filter"]',
        "budget_cap_usd": "0.0",
        "budget_cap_calls_per_hour": "12",
        "sensitivity": "INTERNAL",
        "privacy_gate_approved": "false",
        "hold_guards": ('["C3", "sidekick-packaging", "assessment-board-gate", "rd-deploy-hold-2657"]'),
    }
    fields.update(overrides)
    return "\n".join(f"{k}: {v}" for k, v in fields.items())


def test_valid_manifest_and_failover_routing_happy_path() -> None:
    manifest = parse_role_manifest(_valid_yaml())
    assert manifest.role_id == "pm-upstreamdrift"
    assert manifest.failover_chain == ("codex-cli", "claude-cli", "gemini-cli")
    assert REQUIRED_HOLD_GUARDS.issubset(manifest.hold_guards)

    chosen = select_routed_provider(manifest, unhealthy_providers={"codex-cli"}, calls_last_hour=3, spend_usd_today=0.0)
    assert chosen == "claude-cli"


@pytest.mark.parametrize(
    "bad_yaml",
    [
        ":::not_valid_yaml:::[",
        "- just\n- a\n- list",
        "",
        textwrap.dedent(_valid_yaml()).replace("reports_to: barb\n", ""),
        _valid_yaml() + "\nunexpected_extra_key: true",
        _valid_yaml(cron='"* * *"'),
        _valid_yaml(role_id="linus"),  # #3702 deferred by th_3a8e58d5c846 unless opted in
    ],
)
def test_malformed_yaml_missing_or_extra_keys_and_deferred_linus_fail_closed(
    bad_yaml: str,
) -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(bad_yaml)


def test_non_string_extra_yaml_key_fails_closed_without_sort_type_error() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml() + "\n1: numeric extra\nzzz: string extra")


def test_forged_unhashable_hold_guard_fails_closed() -> None:
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *",
            reports_to="barb",
            failover_chain=("codex-cli",),
            allowed_tools=("gh_read",),
            budget_cap_usd=0.0,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=[["C3"]],  # type: ignore[arg-type]
        )


@pytest.mark.parametrize("nonsemantic_cron", ['"99 * * * *"', '"1,,2 * * * *"'])
def test_cron_contract_is_five_field_canonical_syntax_only(nonsemantic_cron: str) -> None:
    assert parse_role_manifest(_valid_yaml(cron=nonsemantic_cron)).cron == nonsemantic_cron.strip('"')


def test_approved_providers_are_subscription_backed_registry_ids() -> None:
    from backend.staff.quota import BILLING

    role_to_registry = {
        "claude-cli": "claude",
        "codex-cli": "codex",
        "gemini-cli": "gemini",
        "cursor-agent": "cursor-agent",
    }
    expected = {role_id for role_id, provider_id in role_to_registry.items() if BILLING[provider_id] == "subscription"}
    assert rm.APPROVED_PROVIDERS == expected


def test_linus_template_parses_only_with_explicit_dry_run_flag() -> None:
    manifest = parse_role_manifest(_valid_yaml(role_id="linus"), allow_deferred_linus=True)
    assert manifest.role_id == "linus"


@pytest.mark.parametrize(
    "bad_chain",
    [
        "[]",
        '["codex-cli", "codex-cli"]',
        '["codex-cli", "claude-cli", "codex-cli"]',
        '["grok-paygo-api"]',
        '["unknown-provider"]',
    ],
)
def test_invalid_cyclic_or_paygo_failover_chain_fails_closed(bad_chain: str) -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(failover_chain=bad_chain))


def test_exhausted_failover_chain_fails_closed() -> None:
    manifest = parse_role_manifest(_valid_yaml(failover_chain='["codex-cli", "claude-cli"]'))
    with pytest.raises(FailoverExhaustedError):
        select_routed_provider(
            manifest,
            unhealthy_providers={"codex-cli", "claude-cli"},
            calls_last_hour=0,
            spend_usd_today=0.0,
        )


@pytest.mark.parametrize(
    ("usd_raw", "calls_raw"),
    [
        ("true", "10"),
        ("false", "10"),
        ("-0.01", "10"),
        (".nan", "10"),
        (".inf", "10"),
        ("0.0", "true"),
        ("0.0", "0"),
        ("0.0", "-5"),
        ("50.01", "10"),
    ],
)
def test_budget_caps_reject_bool_negative_nonpositive_and_nonfinite(usd_raw: str, calls_raw: str) -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(budget_cap_usd=usd_raw, budget_cap_calls_per_hour=calls_raw))


def test_runtime_throttle_enforces_hourly_call_and_zero_paygo_usd_caps() -> None:
    manifest = parse_role_manifest(_valid_yaml(budget_cap_usd="0.0", budget_cap_calls_per_hour="10"))
    with pytest.raises(BudgetThrottleError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=10)
    with pytest.raises(BudgetThrottleError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=1, spend_usd_today=0.01)
    with pytest.raises(RoleManifestError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=True)  # type: ignore[arg-type]
    with pytest.raises(RoleManifestError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=1, spend_usd_today=math.inf)
    with pytest.raises(RoleManifestError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=-1)


def test_sensitive_role_requires_explicit_privacy_gate_and_redaction_tool() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(sensitivity="SENSITIVE", privacy_gate_approved="false"))
    with pytest.raises(RoleManifestError):
        parse_role_manifest(
            _valid_yaml(
                sensitivity="SENSITIVE",
                privacy_gate_approved="true",
                allowed_tools='["gh_read"]',
            )
        )
    approved = parse_role_manifest(_valid_yaml(sensitivity="SENSITIVE", privacy_gate_approved="true"))
    assert approved.sensitivity == "SENSITIVE"


def test_forged_direct_construction_is_revalidated() -> None:
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *",
            reports_to="barb",
            failover_chain=("grok-paygo-api",),
            allowed_tools=("gh_read",),
            budget_cap_usd=0.0,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=REQUIRED_HOLD_GUARDS,
            allow_deferred_linus=False,
        )


@pytest.mark.parametrize(
    "bad_unhealthy", ["codex-cli", b"codex-cli", None, 5, ["codex-cli"], ("codex-cli",), {"codex-cli", 5}, {5}]
)
def test_unhealthy_providers_fail_closed_on_malformed_precondition(bad_unhealthy: object) -> None:
    manifest = parse_role_manifest(_valid_yaml())
    with pytest.raises(RoleManifestError):
        select_routed_provider(manifest, unhealthy_providers=bad_unhealthy, calls_last_hour=1, spend_usd_today=0.0)  # type: ignore[arg-type]


def test_huge_int_budget_and_spend_raise_role_manifest_error_not_overflow() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(budget_cap_usd="1" + "0" * 400))
    manifest = parse_role_manifest(_valid_yaml())
    with pytest.raises(RoleManifestError):
        select_routed_provider(manifest, unhealthy_providers=set(), calls_last_hour=1, spend_usd_today=10**400)  # type: ignore[arg-type]
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *",
            reports_to="barb",
            failover_chain=("codex-cli",),
            allowed_tools=("gh_read",),
            budget_cap_usd=10**400,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=REQUIRED_HOLD_GUARDS,
        )


def test_role_id_trailing_newline_rejected_quoted_and_block_scalar() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(role_id='"pm-upstreamdrift\\n"'))
    block = _valid_yaml().replace("role_id: pm-upstreamdrift", "role_id: |\n  pm-upstreamdrift")
    with pytest.raises(RoleManifestError):
        parse_role_manifest(block)
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift\n",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *",
            reports_to="barb",
            failover_chain=("codex-cli",),
            allowed_tools=("gh_read",),
            budget_cap_usd=0.0,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=REQUIRED_HOLD_GUARDS,
        )


@pytest.mark.parametrize(
    "bad_cron",
    [
        '"15 * * * *\\n"',
        '"15\\n*\\n*\\n*\\n*"',
        '"15\\t* * * *"',
        '"15 * * * *\\x0b"',
        '" 15 * * * *"',
        '"15 * * * * "',
    ],
)
def test_cron_non_canonical_whitespace_rejected(bad_cron: str) -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(cron=bad_cron))


def test_cron_block_scalar_rejected() -> None:
    block = _valid_yaml().replace('cron: "15 * * * *"', "cron: |\n  15 * * * *")
    with pytest.raises(RoleManifestError):
        parse_role_manifest(block)


def test_cron_trailing_newlines_direct_construction_rejected() -> None:
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *\n\n",
            reports_to="barb",
            failover_chain=("codex-cli",),
            allowed_tools=("gh_read",),
            budget_cap_usd=0.0,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=REQUIRED_HOLD_GUARDS,
        )


def test_cron_step_expression_still_accepted() -> None:
    manifest = parse_role_manifest(_valid_yaml(cron='"0 */2 * * 1-5"'))
    assert manifest.cron == "0 */2 * * 1-5"


def test_oversized_yaml_integer_literal_raises_role_manifest_error() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(budget_cap_usd="1" + "0" * 5000))


def test_non_string_extra_manifest_key_rejected_without_type_error() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml() + "\n1: boom\nzzz: boom")


@pytest.mark.parametrize("unhashable", [["C3"], {"C3": True}, ["C3", "sidekick-packaging"]])
def test_forged_hold_guards_with_unhashable_element_raise_role_manifest_error(
    unhashable: object,
) -> None:
    with pytest.raises(RoleManifestError):
        RoleManifest(
            role_id="pm-upstreamdrift",
            scope=("D-sorganization/UpstreamDrift",),
            cron="15 * * * *",
            reports_to="barb",
            failover_chain=("codex-cli",),
            allowed_tools=("gh_read",),
            budget_cap_usd=0.0,
            budget_cap_calls_per_hour=12,
            sensitivity=rm.Sensitivity.INTERNAL,
            privacy_gate_approved=False,
            hold_guards=[unhashable, *sorted(REQUIRED_HOLD_GUARDS)],  # type: ignore[list-item]
        )


def test_hold_guards_must_preserve_all_standing_holds_and_module_is_assert_free() -> None:
    with pytest.raises(RoleManifestError):
        parse_role_manifest(_valid_yaml(hold_guards='["C3", "sidekick-packaging", "assessment-board-gate"]'))
    tree = ast.parse(Path(rm.__file__).read_text(encoding="utf-8"))
    assert not [n for n in ast.walk(tree) if isinstance(n, ast.Assert)]
