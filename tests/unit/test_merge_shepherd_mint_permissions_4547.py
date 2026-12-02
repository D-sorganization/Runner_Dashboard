"""Keep the shepherd mint within the verified general-agent grant (#4547).

Live GET /app/installations/{id} on 2026-12-01 confirmed checks:read and
issues:write, but no statuses grant. The exact OPEN_PRS_QUERY failed on the
three private repos without checks and succeeded with the permissions below.
This is an offline workflow regression contract, not a live grant assertion.
"""

from pathlib import Path

import yaml

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/merge-shepherd.yml"


def test_shepherd_mints_only_verified_required_permissions() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    mint = next(step for step in steps if step.get("id") == "general-token")
    requested = {key: value for key, value in mint["with"].items() if key.startswith("permission-")}

    assert requested == {
        "permission-contents": "write",
        "permission-pull-requests": "write",
        "permission-actions": "read",
        "permission-checks": "read",
        "permission-issues": "write",
    }


def test_shepherd_uses_owner_installation_token_on_every_runner() -> None:
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"]["shepherd"]["steps"]
    mint = next(step for step in steps if step.get("id") == "general-token")
    assert mint["uses"].startswith("actions/create-github-app-token@")
    assert mint["with"]["app-id"] == "${{ secrets.FLEET_GENERAL_AGENT_APP_ID }}"
    assert mint["with"]["private-key"] == "${{ secrets.FLEET_GENERAL_AGENT_APP_PRIVATE_KEY }}"
    assert mint["with"]["owner"] == "${{ github.repository_owner }}"
    assert "repositories" not in mint["with"]
    shepherd = next(step for step in steps if step.get("name") == "Merge shepherd pass")
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        assert shepherd["env"][key] == "${{ steps.general-token.outputs.token }}"
