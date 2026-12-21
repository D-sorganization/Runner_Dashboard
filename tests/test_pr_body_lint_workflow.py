"""Contracts for the PR body lint reusable caller (RM #2427)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-body-lint.yml"
PINNED_SHA = "4124237d25c8e16b8a92f1a6243400769b5337fe"  # pragma: allowlist secret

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


def test_pr_body_lint_is_a_pull_request_target_caller() -> None:
    workflow = _workflow()
    on = _triggers(workflow)
    target = on["pull_request_target"]
    assert set(target["types"]) == REQUIRED_TRIGGER_TYPES
    assert workflow["permissions"] == {
        "contents": "read",
        "issues": "read",
        "pull-requests": "read",
    }
    job = workflow["jobs"]["lint"]
    assert "runs-on" not in job
    uses = str(job["uses"])
    assert PINNED_SHA in uses
    assert set(job["with"].keys()) == {"enforce_closes", "pr_number", "repo_owner", "repo_name"}
    assert job["with"]["enforce_closes"] is False
    assert "report_only" not in job["with"]
    assert "checkout" not in WORKFLOW.read_text(encoding="utf-8").lower()


def test_pr_body_lint_does_not_trigger_on_merge_group() -> None:
    """Merge-queue runs must never evaluate a PR body (#5179)."""
    on = _triggers(_workflow())
    assert "merge_group" not in on


def test_lint_job_guarded_against_merge_group_event() -> None:
    """Defence in depth: a merge_group payload must skip the reusable call.

    The reusable caller inherits the parent event, so an explicit guard keeps
    the merge queue a no-op even if a future edit adds merge_group to `on`.
    """
    job = _workflow()["jobs"]["lint"]
    guard = str(job.get("if", ""))
    assert "github.event_name != 'merge_group'" in guard


def test_waiver_label_changes_retrigger_the_lint() -> None:
    """`closes-waiver` is added after a PR opens, so `labeled` is load-bearing.

    Without it a waived PR can never turn its failing verdict into a passing
    one, which makes the waiver branch of the #5179 rule unreachable in CI.
    """
    types = set(_triggers(_workflow())["pull_request_target"]["types"])
    assert {"labeled", "unlabeled"} <= types
