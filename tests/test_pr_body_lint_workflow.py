"""Contracts for the PR body lint reusable caller (RM #2427)."""

from __future__ import annotations

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-body-lint.yml"
PINNED_SHA = "4124237d25c8e16b8a92f1a6243400769b5337fe"  # pragma: allowlist secret


def test_pr_body_lint_is_a_pull_request_target_caller() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    on = workflow.get("on", workflow.get(True, {}))
    assert isinstance(on, dict)
    target = on["pull_request_target"]
    assert set(target["types"]) == {"opened", "edited"}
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
