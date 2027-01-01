"""Exercise the label views with local policy and workflow fixtures only."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from routers import label_guidance as labels

pytestmark = pytest.mark.unit


@pytest.fixture
def policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "policy.json"
    monkeypatch.setattr(labels, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(labels, "_POLICY_PATH", path)
    return path


@pytest.mark.parametrize("content", ["{", "[]"])
async def test_unusable_policy_keeps_guidance_but_cannot_pass_audit(policy: Path, content: str) -> None:
    policy.write_text(content, encoding="utf-8")
    guidance = json.loads((await labels.get_label_guidance()).body)
    assert guidance["taxonomy"]["d-sorg-fleet-bulk"]["purpose"]
    assert guidance["workflow_classes"] == {}
    audit = json.loads((await labels.get_label_audit()).body)
    assert audit["ok"] is False
    assert audit["policy_errors"] == [f"policy file could not be loaded: {policy}"]
    assert audit["violations"] == audit["recommendations"] == []


async def test_policy_purpose_is_a_per_request_overlay(policy: Path) -> None:
    label = "d-sorg-fleet-bulk"
    policy.write_text(json.dumps({"label_taxonomy": {label: {}}}), encoding="utf-8")
    original = json.loads((await labels.get_label_guidance()).body)["taxonomy"][label]
    override = {"purpose": "Sample workload", "workload": "ignored"}
    policy.write_text(json.dumps({"label_taxonomy": {label: override}}), encoding="utf-8")
    changed = json.loads((await labels.get_label_guidance()).body)["taxonomy"][label]
    assert changed == {**original, "purpose": "Sample workload"}
    policy.write_text("{}", encoding="utf-8")
    assert json.loads((await labels.get_label_guidance()).body)["taxonomy"][label] == original


async def test_audit_separates_unknown_forbidden_and_neutral_jobs(policy: Path) -> None:
    workflows = policy.parent / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "example.yml").write_text(
        """jobs:
  unknown: {runs-on: [slow, d-sorg-fleet-other, slow]}
  forbidden: {runs-on: [fast, slow]}
  neutral: {runs-on: linux}
  good: {runs-on: fast}
  reusable: {uses: ./other.yml}
  no_label: {steps: []}
  incomplete: null
""",
        encoding="utf-8",
    )
    rules = {"recommended_labels": ["fast"], "forbidden_labels": ["slow"], "workflows": ["example.yml"]}
    config = {
        "neutral_labels": ["linux"],
        "label_taxonomy": {"fast": {}, "slow": {}},
        "workflow_classes": {"build": rules},
    }
    policy.write_text(json.dumps(config), encoding="utf-8")
    result = json.loads((await labels.get_label_audit()).body)
    assert result["ok"] is False
    assert result["policy_errors"] == []
    unknown, forbidden = result["violations"]
    assert unknown["job"] == "unknown" and unknown["labels"] == ["d-sorg-fleet-other", "slow"]
    assert "unknown tier label(s): d-sorg-fleet-other" in unknown["message"]
    assert forbidden["job"] == "forbidden" and "forbidden tier label(s): slow" in forbidden["message"]
    assert [(r["job"], r["recommended_labels"]) for r in result["recommendations"]] == [("neutral", ["fast"])]


async def test_missing_workflow_directory_and_invalid_classes_are_reported_together(policy: Path) -> None:
    rules = {"recommended_labels": ["unknown"], "workflows": ["absent.yml"]}
    policy.write_text(json.dumps({"workflow_classes": {"broken": 1, "build": rules}}), encoding="utf-8")
    view = json.loads((await labels.get_label_guidance()).body)
    assert list(view["workflow_classes"]) == ["build"]
    result = json.loads((await labels.get_label_audit()).body)
    assert result["ok"] is False
    assert set(result["policy_errors"]) == {
        f"workflow directory not found: {policy.parent / '.github' / 'workflows'}",
        "broken: workflow class policy must be a mapping",
        "build: unknown label 'unknown' in recommended_labels",
        "build: workflow file not found: absent.yml",
    }


@pytest.mark.parametrize("content", ["jobs: [", "[]", "jobs: [one]"])
def test_invalid_workflow_has_no_job_labels(tmp_path: Path, content: str) -> None:
    workflow = tmp_path / "broken.yml"
    workflow.write_text(content, encoding="utf-8")
    assert labels._load_workflow_labels(workflow) == []
