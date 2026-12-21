"""Contracts for the vendored, report-only PR body lint (public repo: no internal reusable call)."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

from scripts.fork_pr_runner_guard import SAME_REPO_GUARD, requires_conjunct

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-body-lint.yml"
UNTRUSTED_REFS = ("head.sha", "head.ref", "refs/pull/", "/merge")

# Mirror of the verify-action-pin-uniformity gate in ci-standard.yml (#390):
# a vendored workflow that copies a stale pin turns ci-health-check red.
GUARDED_ACTIONS = frozenset(
    {
        "checkout",
        "setup-python",
        "setup-node",
        "github-script",
        "upload-artifact",
        "download-artifact",
        "create-github-app-token",
    }
)
_PINNED_ACTION = re.compile(r"uses:\s+actions/([a-z-]+)@([0-9a-f]{40})")

# The closes-waiver label and the PR title/body are both mutable after a PR is
# opened, so the linter has to re-evaluate on every mutation that can change the
# verdict. `labeled`/`unlabeled` in particular make the waiver usable at all.
REQUIRED_TRIGGER_TYPES = {
    "opened",
    "edited",
    "reopened",
    "synchronize",
    "labeled",
    "unlabeled",
    "ready_for_review",
}


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    on = workflow.get("on", workflow.get(True, {}))
    assert isinstance(on, dict)
    return on


def _steps() -> list[dict]:
    return list(_workflow()["jobs"]["lint"]["steps"])


def _step(name_part: str) -> dict:
    return next(step for step in _steps() if name_part in str(step.get("name", "")))


def test_pr_body_lint_is_vendored_report_only_on_the_fleet_label() -> None:
    workflow = _workflow()
    assert set(_triggers(workflow)["pull_request"]["types"]) == REQUIRED_TRIGGER_TYPES
    assert workflow["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}
    job = workflow["jobs"]["lint"]
    assert job["runs-on"] == "d-sorg-fleet"
    assert "uses" not in job  # a public repo cannot call an internal reusable workflow
    assert all("Repository_Management" not in str(step.get("uses", "")) for step in job["steps"])
    commands = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "python -m shared_scripts.pr_closing_ref" in commands
    assert "python -m scripts.check_pr_closes_link --report-only" in commands
    assert "continue-on-error" not in WORKFLOW.read_text(encoding="utf-8")
    assert (REPO_ROOT / "shared_scripts" / "pr_closing_ref.py").is_file()


def test_pull_request_event_only_checks_out_the_trusted_base() -> None:
    """pull_request_target is restricted on public repos; no PR-head checkout, no secrets."""
    assert "pull_request_target" not in _triggers(_workflow())
    (step,) = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert step["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert step["with"]["persist-credentials"] is False
    assert not any(marker in str(s) for s in _steps() for marker in UNTRUSTED_REFS)
    assert "secrets." not in WORKFLOW.read_text(encoding="utf-8")


def test_lint_scripts_are_skipped_with_a_warning_until_they_reach_base() -> None:
    """Bootstrap: base has no vendored script before this change merges; report-only must not fail."""
    run = _step("closing reference")["run"]
    assert "::warning::" in run
    assert "GITHUB_STEP_SUMMARY" in run


def test_pr_metadata_reaches_scripts_through_env_not_shell_interpolation() -> None:
    assert all("github.event.pull_request" not in str(step.get("run", "")) for step in _steps())


def test_pr_body_lint_does_not_trigger_on_merge_group() -> None:
    """Merge-queue runs must never evaluate a PR body (#5179)."""
    on = _triggers(_workflow())
    assert "merge_group" not in on


def test_lint_job_guarded_against_merge_group_event() -> None:
    """Defence in depth: a merge_group payload must skip the reusable call.

    The reusable caller inherits the parent event, so an explicit guard keeps
    the merge queue a no-op even if a future edit adds merge_group to `on`.

    The fork half is asserted through ``requires_conjunct`` against the repo's
    own ``SAME_REPO_GUARD`` instead of by substring: the bare same-repo
    comparison alone satisfies a substring check yet is rejected by
    ``test_fork_pr_runner_guard.py``, which is how a head went red carrying a
    green copy of this suite (#5203 review P2).
    """
    job = _workflow()["jobs"]["lint"]
    guard = str(job.get("if", ""))
    assert "github.event_name != 'merge_group'" in guard
    assert requires_conjunct(job.get("if"), SAME_REPO_GUARD)  # canonical fork half


def test_waiver_label_changes_retrigger_the_lint() -> None:
    """`closes-waiver` is added after a PR opens, so `labeled` is load-bearing.

    Without it a waived PR can never turn its failing verdict into a passing
    one, which makes the waiver branch of the #5179 rule unreachable in CI.
    """
    types = set(_triggers(_workflow())["pull_request"]["types"])
    assert {"labeled", "unlabeled"} <= types


def test_guarded_action_pins_stay_uniform_across_workflows() -> None:
    """Every guarded action resolves to one SHA fleet-wide, as ci-health-check demands.

    The vendored workflow copies pins from main; a stale copy (e.g. an old
    setup-python SHA) fails verify-action-pin-uniformity for the whole PR.
    """
    pins: dict[str, set[str]] = {action: set() for action in GUARDED_ACTIONS}
    for workflow_file in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        for line in workflow_file.read_text(encoding="utf-8").splitlines():
            match = _PINNED_ACTION.search(line)
            if match and match.group(1) in pins:
                pins[match.group(1)].add(match.group(2))
    drifted = {action: sorted(shas) for action, shas in pins.items() if len(shas) > 1}
    assert not drifted, f"actions/{drifted} carry inconsistent SHA pins across .github/workflows"
