"""RD #4547: the merge-shepherd fleet token must request checks/statuses/issues scopes.

The minted ``FLEET_GENERAL_AGENT`` token powers the whole shepherd pass:
automerge_guard reads check runs and commit statuses to decide arm eligibility,
and the pass posts blocking/disarm comments on issues across fleet repos. A
token minted without those installation-token scopes dies with
``Resource not accessible by integration`` and silently arms nothing.

Contract: the "Mint fleet general-agent token" step requests the three scopes
explicitly, keeps the arm-critical scopes it already had, and never widens to
organization/admin permission scopes.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "merge-shepherd.yml"
_STEP_NAME = "Mint fleet general-agent token"

# The P0 scopes from issue #4547: check runs and statuses must be readable and
# issue comments writable for every repo the shepherd arms.
_REQUIRED_SCOPES = {
    "permission-checks": "read",
    "permission-statuses": "read",
    "permission-issues": "write",
}

# Scopes the pass already depends on (arm/disarm writes and Actions reads);
# pinned so a later "minimal" edit cannot shrink them away.
_ARM_CRITICAL_SCOPES = {
    "permission-contents": "write",
    "permission-pull-requests": "write",
    "permission-actions": "read",
}

_FORBIDDEN_SCOPE_PREFIXES = (
    "permission-administration",
    "permission-organizations",
    "permission-organization",
    "permission-enterprise",
    "permission-meta",
)


def _mint_step_with() -> dict[str, object]:
    assert _WORKFLOW.is_file(), f"missing workflow: {_WORKFLOW}"
    data = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    steps = data["jobs"]["shepherd"]["steps"]
    step = next((s for s in steps if s.get("name") == _STEP_NAME), None)
    assert step is not None, f"{_WORKFLOW.name}: no step named {_STEP_NAME!r}"
    assert "create-github-app-token" in str(step.get("uses", "")), (
        f"{_STEP_NAME} must mint via actions/create-github-app-token, got {step.get('uses')!r}"
    )
    with_block = step.get("with")
    assert isinstance(with_block, dict), f"{_STEP_NAME}: `with:` must be a mapping"
    return with_block


def _wrong_scopes(with_block: dict[str, object], expected: dict[str, str]) -> list[str]:
    return [
        f"{key}: got {with_block.get(key)!r}, want {value!r}"
        for key, value in expected.items()
        if with_block.get(key) != value
    ]


@pytest.mark.unit
def test_mint_step_requests_checks_statuses_issues_scopes() -> None:
    """#4547 P0: the mint step explicitly requests the three missing scopes."""
    wrong = _wrong_scopes(_mint_step_with(), _REQUIRED_SCOPES)
    assert not wrong, (
        f"{_STEP_NAME} must request " + ", ".join(f"{k}: {v}" for k, v in _REQUIRED_SCOPES.items()) + f"; {wrong}"
    )


@pytest.mark.unit
def test_mint_step_keeps_arm_critical_scopes() -> None:
    wrong = _wrong_scopes(_mint_step_with(), _ARM_CRITICAL_SCOPES)
    assert not wrong, f"{_STEP_NAME} lost arm-critical scopes: {wrong}"


@pytest.mark.unit
def test_mint_step_never_widens_to_org_or_admin_scopes() -> None:
    with_block = _mint_step_with()
    widened = [key for key in with_block if str(key).lower().startswith(_FORBIDDEN_SCOPE_PREFIXES)]
    assert not widened, f"{_STEP_NAME} must not request org/admin scopes (no admin bypass): {widened}"
