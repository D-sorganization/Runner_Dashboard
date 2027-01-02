"""Inventory of rules that block lanes, with a keep / relax / remove verdict (#5683).

Every rule that can stop a lane from finishing is listed once, with what it
protects, how its cost is measured, where it is enforced, and the verdict.
Cost measurement basis is the lane-ledger blocked-share / tokens-per-completed
window in :mod:`staff.fleet_measurement` (#5685). The shipped :data:`INVENTORY`
still carries the explicit per-rule ``unmeasured`` cost basis: the shared fleet
baseline is not per-rule attribution, and the expert-panel / Bob attribution
input named in #5683 has not landed. :func:`attribute_blocked` measures
per-rule blocked runs and tokens from ledger-like rows, and
:func:`apply_measured_costs` replaces each ``unmeasured`` cost basis with its
measured figure once that input is supplied. The engine is #5698; supplying and
applying the input stays open in #5695.
Required CI, independent review, and the no-admin-merge rule stay (issue
#5683); :data:`MANDATED_KEEP_IDS` pins them so a later edit cannot quietly
relax them.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

# Reused from lane_ledger (DRY): a second body-identical copy failed
# tests/test_no_duplicate_top_level_functions.py in CI on this PR.
from lane_ledger import _require_str  # noqa: PLC2701
from staff.fleet_measurement import _require_count, measure_window  # noqa: PLC2701

Verdict = str  # one of "keep" / "relax" / "remove"
UNATTRIBUTED = "unattributed"  # blocked rows not mapped to an inventoried rule

_COST_BASIS = (
    "unmeasured per-rule blocked runs and tokens; shared fleet-wide baseline only: "
    "lane-ledger window (staff.fleet_measurement.measure_window, #5685 baseline "
    "391/789 blocked); per-rule attribution tracked in #5695"
)

MANDATED_KEEP_IDS = ("required-ci", "independent-exact-head-review", "no-admin-merge")
_VERDICTS = frozenset({"keep", "relax", "remove"})


@dataclass(frozen=True)
class BlockingRule:
    """One lane-blocking rule and its #5683 verdict. All fields are required."""

    rule_id: str
    name: str
    protects: str
    cost_basis: str
    verdict: Verdict
    enforcement: str
    rationale: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "rule_id", _require_str(self.rule_id, "rule_id"))
        object.__setattr__(self, "name", _require_str(self.name, "name"))
        object.__setattr__(self, "protects", _require_str(self.protects, "protects"))
        object.__setattr__(self, "cost_basis", _require_str(self.cost_basis, "cost_basis"))
        object.__setattr__(self, "enforcement", _require_str(self.enforcement, "enforcement"))
        object.__setattr__(self, "rationale", _require_str(self.rationale, "rationale"))
        if self.verdict not in _VERDICTS:
            raise ValueError(f"verdict must be one of {sorted(_VERDICTS)}, got {self.verdict!r}")

    def to_dict(self) -> dict[str, str]:
        return {
            "rule_id": self.rule_id,
            "name": self.name,
            "protects": self.protects,
            "cost_basis": self.cost_basis,
            "verdict": self.verdict,
            "enforcement": self.enforcement,
            "rationale": self.rationale,
        }


@dataclass(frozen=True)
class RuleAttribution:
    """Measured blocked-run/token attribution for one inventoried rule (#5698).

    Pre: ``rule_id`` is a non-empty string; the four counts are non-negative
    ints (bools, floats including NaN/inf rejected) and blocked counts never
    exceed their totals. Post: :meth:`as_cost_basis` renders the measured
    figure that replaces the ``unmeasured`` #5683 basis for this rule.
    """

    rule_id: str
    blocked_runs: int
    blocked_tokens: int
    total_runs: int
    total_tokens: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "rule_id", _require_str(self.rule_id, "rule_id"))
        object.__setattr__(self, "blocked_runs", _require_count(self.blocked_runs, "blocked_runs"))
        object.__setattr__(self, "blocked_tokens", _require_count(self.blocked_tokens, "blocked_tokens"))
        object.__setattr__(self, "total_runs", _require_count(self.total_runs, "total_runs"))
        object.__setattr__(self, "total_tokens", _require_count(self.total_tokens, "total_tokens"))
        if self.blocked_runs > self.total_runs:
            raise ValueError("blocked_runs must not exceed total_runs")
        if self.blocked_tokens > self.total_tokens:
            raise ValueError("blocked_tokens must not exceed total_tokens")

    def as_cost_basis(self) -> str:
        """Render the measured cost basis that replaces the ``unmeasured`` text."""
        return (
            f"measured per-rule attribution: {self.blocked_runs} blocked runs and "
            f"{self.blocked_tokens} blocked tokens attributable to {self.rule_id} "
            f"across {self.total_runs} runs ({self.total_tokens} tokens) in the measured window"
        )

    def to_dict(self) -> dict[str, str | int]:
        return {
            "rule_id": self.rule_id,
            "blocked_runs": self.blocked_runs,
            "blocked_tokens": self.blocked_tokens,
            "total_runs": self.total_runs,
            "total_tokens": self.total_tokens,
        }


def _rule(
    rule_id: str,
    name: str,
    protects: str,
    verdict: Verdict,
    enforcement: str,
    rationale: str,
) -> BlockingRule:
    return BlockingRule(
        rule_id=rule_id,
        name=name,
        protects=protects,
        cost_basis=_COST_BASIS,
        verdict=verdict,
        enforcement=enforcement,
        rationale=rationale,
    )


INVENTORY: tuple[BlockingRule, ...] = (
    _rule(
        "required-ci",
        "Required CI checks must pass",
        "broken or unbuildable code reaching main",
        "keep",
        "branch protection / merge queue required checks",
        "Mandated stay by #5683; a red required check is the cheapest place to stop a bad merge.",
    ),
    _rule(
        "independent-exact-head-review",
        "Independent exact-head review before merge",
        "self-reviewed or stale-head merges landing unexamined code",
        "keep",
        "merge_shepherd exact-head verdict gate (backend/coordination/merge_shepherd_exact_head.py)",
        "Mandated stay by #5683; review is what makes auto-merge safe, so its wait is accepted cost.",
    ),
    _rule(
        "no-admin-merge",
        "No admin / bypass merges",
        "protection bypass becoming the normal path around review and CI",
        "keep",
        "repository rulesets; automerge_guard is the only arming route",
        "Mandated stay by #5683; bypass merges destroy the evidence the other two rules create.",
    ),
    _rule(
        "reviewer-family-separation",
        "Reviewer identity/family separation from the author",
        "the author's own session/account rubber-stamping its own head",
        "keep",
        "merge guard (#5692/#5693: same-family and same-model PASSes count; only the authoring session "
        "and author account are excluded); merge_shepherd family_quorum defaults to 1 (off); "
        "a distinct-family quorum applies only in staff/review_arm/policy.py for high-risk heads "
        "under an enabled playbook",
        "Keep the authoring-session/author-account exclusion; there is no general same-family bar at "
        "the default family_quorum=1, and the #5692/#5693 counting is the current contract. "
        "Relaxing identity checks is explicitly out of scope here.",
    ),
    _rule(
        "owner-holds",
        "Owner holds (do-not-merge and held issues)",
        "work the owner has frozen (e.g. RD#2657/#2880, Sidekick packaging) being changed anyway",
        "keep",
        "do-not-merge / needs-owner labels and the fleet hold list in AGENTS.md",
        "Holds are owner decisions, not lane rules; removing one needs the owner, not this inventory.",
    ),
    _rule(
        "fleet-guard-hooks",
        "Fleet-guard git hooks (pre-push/pre-commit)",
        "secrets, conflict markers, and guard violations reaching the remote",
        "keep",
        "global core.hooksPath shims installed by `fleet-guard install` from "
        "Repository_Management shared_scripts/fleet_guard",
        "Cost is local and seconds; the failure it prevents (a leaked secret) is not reversible by revert.",
    ),
    _rule(
        "claim-lease-before-code",
        "Claim a lease on the RM board before editing",
        "two lanes editing the same issue/PR and wasting a whole session each",
        "keep",
        "Repository_Management #3110 claim board + RD coordination claims API",
        "One comment is cheap against a duplicated lane; the shared claim_state table (#5278) makes it atomic.",
    ),
    _rule(
        "wip-cap",
        "Fleet WIP cap on active PRs (staff wrapper enforcement)",
        "review capacity being spent on stale heads instead of current work",
        "relax",
        "enforced in staff runs: backend/staff/wrappers/gh calls check_wip_gate "
        "(backend/staff/gh_wip_gate_guard.py, FLEET_ACTIVE_CAP=10, fail-closed on guard error) and "
        "backend/staff/github_run_env.py puts that wrapper first on PATH; advisory only in the "
        "installed fleet-gh tree (gh_app_credential.py), where #5113 leaves it advisory pending "
        "acceptance evidence — that advisory status is not this repo's staff wrapper",
        "Relax the enforced staff path to match #5113: enforcing a hard refusal there contradicts "
        "#5113 item 1 until its acceptance evidence lands, so align/file that conflict rather than "
        "calling the staff cap advisory. As a hard gate at 10 it blocks finishing lanes to satisfy a count.",
    ),
    _rule(
        "drain-directive",
        "Drain directive refuses new PRs into drained/on-hold repos",
        "new work being created in a repo the owner/fleet has drained or put on hold",
        "keep",
        "backend/staff/wrappers/gh via check_drain_gate_for_pr_create "
        "(backend/staff/gh_drain_gate_guard.py) refuses pr create (exit 2)",
        "A drained repo must not gain new heads; the refusal is at creation time, before a lane burns a session.",
    ),
    _rule(
        "usage-limit-stop",
        "Usage-limit stop (halt lane until reset, no retry loop)",
        "retry storms against an exhausted provider quota wasting runs and masking the reset time",
        "keep",
        "docs/agents/lane-rules-v2.md (agy/gemini: stop, record reset time, do not retry before it; "
        "codex: halt the whole lane until reset); named in AGENTS.md lane rules",
        "The stop is the quota contract, not a throughput preference; retrying early cannot produce a finished lane.",
    ),
    _rule(
        "lane-open-pr-cap-5",
        "Open-PR cap of 5 per lane per repo",
        "one lane flooding a repo with open heads beyond review capacity",
        "keep",
        "docs/agents/lane-rules-v2.md: max 5 open PRs per lane per repo, past that fix CI on own "
        "open PRs instead of opening new ones; separate from the fleet-wide FLEET_ACTIVE_CAP=10 "
        "staff WIP cap (wip-cap entry)",
        "Per-lane cap distinct from the fleet cap of 10: it bounds a single lane's footprint while "
        "the fleet cap bounds aggregate active PRs.",
    ),
    _rule(
        "pr-size-as-gate",
        "500-line PR size as a merge gate",
        "oversized changes hiding risk in review",
        "remove",
        "none (advisory count only, per AGENTS.md: warn, never fail)",
        "Remove the gate habit, keep the signal: RD already treats size as warn-only, and splitting a "
        "cohesive fix to hit a line count costs more blocked tokens than the review time it saves.",
    ),
    _rule(
        "spec-check-and-fragments",
        "Spec check and per-PR change fragments",
        "backend changes landing without a specification trace",
        "keep",
        ".github/workflows/ci-spec-check.yml + scripts/changes_fragment.py",
        "The fragment is one generated file; the alternative is silent spec drift on every backend PR.",
    ),
    _rule(
        "judgement-pickability",
        "Pickability check (judgement:design / judgement:contested labels)",
        "lanes implementing contested designs that are sent back at review",
        "keep",
        "dispatch pickability check in AGENTS.md (issue taxonomy and dispatch)",
        "A blocked-at-dispatch lane costs minutes; a blocked-at-review lane costs the whole session.",
    ),
    _rule(
        "gh-identity-check",
        "Fleet App identity check before any gh write (gh api user must 403)",
        "writes landing under the owner's personal token instead of the fleet bot",
        "keep",
        "fleet gh wrapper + AGENTS.md agent-identity rules",
        "Security rule, not throughput rule: a wrong-identity write is an audit and credential incident.",
    ),
    _rule(
        "automerge-guard-arming",
        "Arming only through automerge_guard.py",
        "PRs queued with the wrong merge method or bypassing the merge queue",
        "keep",
        "scripts/automerge_guard.py (sole sanctioned arming route)",
        "One command replacing ad-hoc merge calls; the guard is what keeps queue invariants checkable.",
    ),
    _rule(
        "premium-model-explicit-lane",
        "Premium models need an explicit complex-work lane",
        "routine work spending premium quota (#5678 model-tier routing)",
        "keep",
        "auto-refill cheap-tier default + premium flag on the lanes tile (#5678)",
        "This rule already routes by tier; keeping it is what keeps routine lanes off premium models.",
    ),
)


def validate_inventory(inventory: Sequence[BlockingRule]) -> Sequence[BlockingRule]:
    """Pre: ids unique, non-empty. Post: every mandated-stay rule present with verdict ``keep``."""
    if isinstance(inventory, (str, bytes)) or not isinstance(inventory, Sequence):
        raise TypeError(f"inventory must be a sequence of BlockingRule, got {type(inventory).__name__}")
    if not inventory:
        raise ValueError("inventory must not be empty")
    seen: set[str] = set()
    for rule in inventory:
        if not isinstance(rule, BlockingRule):
            raise TypeError(f"inventory entries must be BlockingRule, got {type(rule).__name__}")
        if rule.rule_id in seen:
            raise ValueError(f"duplicate rule_id {rule.rule_id!r}")
        seen.add(rule.rule_id)
    by_id = {rule.rule_id: rule for rule in inventory}
    for rule_id in MANDATED_KEEP_IDS:
        if rule_id not in by_id:
            raise ValueError(f"inventory missing mandated rule {rule_id!r}")
        if by_id[rule_id].verdict != "keep":
            raise ValueError(f"mandated rule {rule_id!r} must stay verdict=keep, got {by_id[rule_id].verdict!r}")
    return inventory


def attribute_blocked(
    records: Sequence[Mapping[str, Any]],
    inventory: Sequence[BlockingRule] = INVENTORY,
) -> dict[str, RuleAttribution]:
    """Measure blocked runs and tokens attributable to each inventoried rule (#5698).

    Pre: ``inventory`` is valid; ``records`` is a sequence of mappings, each
    carrying ``rule_id`` (an inventory rule id or :data:`UNATTRIBUTED`) plus the
    ``status``/``outcome`` and token fields accepted by
    :func:`staff.fleet_measurement.measure_window`.
    Post: one :class:`RuleAttribution` for every inventory rule id and one for
    :data:`UNATTRIBUTED`; each rule's counts equal :func:`measure_window` over
    the rows citing that rule, so no row is dropped or double-counted.
    """
    validate_inventory(inventory)
    if isinstance(records, (str, bytes)) or not isinstance(records, Sequence):
        raise TypeError(f"records must be a Sequence of mappings, got {type(records).__name__}")
    rule_ids = [rule.rule_id for rule in inventory]
    allowed = frozenset(rule_ids) | {UNATTRIBUTED}
    grouped: dict[str, list[Mapping[str, Any]]] = {rule_id: [] for rule_id in (*rule_ids, UNATTRIBUTED)}
    for rec in records:
        if not isinstance(rec, Mapping):
            raise TypeError(f"record must be a Mapping, got {type(rec).__name__}")
        if "rule_id" not in rec:
            raise ValueError("record missing rule_id")
        rule_id = _require_str(rec["rule_id"], "rule_id")
        if rule_id not in allowed:
            raise ValueError(f"rule_id must be an inventoried rule id or {UNATTRIBUTED!r}")
        grouped[rule_id].append(rec)
    result: dict[str, RuleAttribution] = {}
    for rule_id in (*rule_ids, UNATTRIBUTED):
        measured = measure_window(grouped[rule_id])
        result[rule_id] = RuleAttribution(
            rule_id=rule_id,
            blocked_runs=measured["blocked_runs"],
            blocked_tokens=measured["blocked_tokens"],
            total_runs=measured["total_runs"],
            total_tokens=measured["total_tokens"],
        )
    return result


def apply_measured_costs(
    attribution: Mapping[str, RuleAttribution],
    inventory: Sequence[BlockingRule] = INVENTORY,
) -> tuple[BlockingRule, ...]:
    """Replace every rule's ``unmeasured`` cost basis with its measured figure (#5698).

    Pre: ``inventory`` is valid; ``attribution`` is a mapping keyed by exactly
    the inventory rule ids plus :data:`UNATTRIBUTED`, and each value is a
    :class:`RuleAttribution` whose ``rule_id`` matches its key.
    Post: same rules in the same order with verdicts and other fields
    unchanged, each ``cost_basis`` equal to its attribution row's
    :meth:`RuleAttribution.as_cost_basis`.
    """
    validate_inventory(inventory)
    if not isinstance(attribution, Mapping):
        raise TypeError(f"attribution must be a Mapping, got {type(attribution).__name__}")
    rule_ids = [rule.rule_id for rule in inventory]
    expected = frozenset(rule_ids) | {UNATTRIBUTED}
    missing = expected - set(attribution)
    if missing:
        raise ValueError(f"attribution missing keys: {', '.join(sorted(missing))}")
    unknown = set(attribution) - expected
    if unknown:
        raise ValueError(f"attribution has unknown keys: {', '.join(sorted(str(k) for k in unknown))}")
    for key in sorted(expected):
        row = attribution[key]
        if not isinstance(row, RuleAttribution):
            raise TypeError(f"attribution[{key!r}] must be a RuleAttribution, got {type(row).__name__}")
        if row.rule_id != key:
            raise ValueError(f"attribution[{key!r}].rule_id does not match its key")
    measured = tuple(replace(rule, cost_basis=attribution[rule.rule_id].as_cost_basis()) for rule in inventory)
    validate_inventory(measured)
    return measured


def rules_by_verdict(inventory: Sequence[BlockingRule] = INVENTORY) -> dict[str, tuple[BlockingRule, ...]]:
    """Group rules by verdict; each rule appears exactly once across the groups."""
    validate_inventory(inventory)
    grouped: dict[str, list[BlockingRule]] = {verdict: [] for verdict in sorted(_VERDICTS)}
    for rule in inventory:
        grouped[rule.verdict].append(rule)
    return {verdict: tuple(rules) for verdict, rules in grouped.items()}


def summarize(inventory: Sequence[BlockingRule] = INVENTORY) -> dict[str, int]:
    """Count rules by verdict. Post: counts sum to ``total``."""
    grouped = rules_by_verdict(inventory)
    return {
        "total": sum(len(rules) for rules in grouped.values()),
        "keep": len(grouped["keep"]),
        "relax": len(grouped["relax"]),
        "remove": len(grouped["remove"]),
    }
