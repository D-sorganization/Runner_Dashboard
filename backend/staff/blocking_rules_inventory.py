"""Inventory of rules that block lanes, with a keep / relax / remove verdict (#5683).

Every rule that can stop a lane from finishing is listed once, with what it
protects, how its cost is measured, where it is enforced, and the verdict.
Cost measurement is the lane-ledger blocked-share / tokens-per-completed
window in :mod:`staff.fleet_measurement` (#5685): a rule's cost is the
blocked runs and tokens attributable to it in that measurement, not a guess.
Required CI, independent review, and the no-admin-merge rule stay (issue
#5683); :data:`MANDATED_KEEP_IDS` pins them so a later edit cannot quietly
relax them.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

Verdict = str  # one of "keep" / "relax" / "remove"

_COST_BASIS = (
    "blocked runs and tokens in the lane-ledger window "
    "(staff.fleet_measurement.measure_window, #5685 baseline 391/789 blocked)"
)

MANDATED_KEEP_IDS = ("required-ci", "independent-exact-head-review", "no-admin-merge")
_VERDICTS = frozenset({"keep", "relax", "remove"})


def _require_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value.strip()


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
        "the author's own model family rubber-stamping its own head",
        "keep",
        "family-quorum verdicts (backend/coordination/merge_shepherd_family_quorum.py)",
        "Keep for the merge verdict; the cost is reviewer wait, already bounded by the review pool. "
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
        "fleet-guard hooks installed by the fleet gh wrapper",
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
        "WIP caps on open PRs per lane",
        "review capacity being spent on stale heads instead of current work",
        "relax",
        "backend/staff/gh_wip_gate_guard.py (advisory)",
        "Keep advisory only: enforcement stays off until the #5113 acceptance evidence lands. "
        "As a hard gate it blocks finishing lanes to satisfy a count.",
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
