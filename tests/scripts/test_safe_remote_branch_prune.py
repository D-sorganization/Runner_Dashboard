"""Contracts for the weekly safe remote-branch pruner (issue 4927)."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from private_topology_guard import scan_text

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "safe_remote_branch_prune.py"
_WORKFLOW = _REPO / ".github" / "workflows" / "safe-remote-branch-prune.yml"

NOW = datetime(2026, 12, 6, tzinfo=UTC)
STALE = (NOW - timedelta(days=15)).strftime("%Y-%m-%dT%H:%M:%SZ")
YOUNG = (NOW - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _load():
    spec = importlib.util.spec_from_file_location("safe_remote_branch_prune", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _branch(name: str, committed_at: str, *, merged: bool = False, sha: str = "abc") -> dict:
    return {"name": name, "sha": sha, "committed_at": committed_at, "merged": merged}


def _repo(**overrides) -> dict:
    payload = {
        "default_branch": "main",
        "open_refs": [],
        "live_refs": [],
        "branches": [],
    }
    payload.update(overrides)
    return payload


@pytest.mark.unit
def test_protected_open_live_and_young_are_kept() -> None:
    mod = _load()
    snapshot = {
        "repos": {
            "UpstreamDrift": _repo(
                open_refs=["feat/open"],
                live_refs=["feat/live"],
                branches=[
                    _branch("main", STALE, merged=True),
                    _branch("release/1", STALE),
                    _branch("keep-pr-10507", STALE),
                    _branch("feat/open", STALE),
                    _branch("feat/live", STALE),
                    _branch("feat/young", YOUNG),
                ],
            )
        }
    }
    plan = mod.plan_prune(snapshot, now=NOW, dry_run=True)
    reasons = {item["name"]: item["reason"] for item in plan["decisions"]}
    assert reasons["main"] == "protected"
    assert reasons["release/1"] == "protected"
    assert reasons["keep-pr-10507"] == "protected"
    assert reasons["feat/open"] == "open_pr"
    assert reasons["feat/live"] == "live_ref"
    assert reasons["feat/young"] == "young"
    assert plan["delete_count"] == 0


@pytest.mark.unit
def test_stale_unreferenced_and_merged_are_deletes_and_out_of_scope_repo_is_excluded() -> None:
    mod = _load()
    snapshot = {
        "repos": {
            "Tools": _repo(
                branches=[
                    _branch("old/stale", STALE),
                    _branch("young/merged", YOUNG, merged=True),
                ]
            ),
            "HeldOut": _repo(branches=[_branch("old/stale", STALE)]),
        }
    }
    plan = mod.plan_prune(snapshot, now=NOW, dry_run=True)
    chosen = {(item["repo"], item["name"]): item for item in plan["decisions"]}
    assert chosen[("Tools", "old/stale")]["action"] == "delete"
    assert chosen[("Tools", "old/stale")]["reason"] == "stale_unreferenced"
    assert chosen[("Tools", "young/merged")]["reason"] == "merged"
    assert chosen[("HeldOut", "old/stale")]["action"] == "keep"
    assert chosen[("HeldOut", "old/stale")]["reason"] == "excluded"
    assert mod.repo_excluded("HeldOut")
    assert not mod.repo_excluded("Tools")
    assert set(mod.CORE_REPOS) == {
        "UpstreamDrift",
        "Tools",
        "Runner_Dashboard",
        "Repository_Management",
        "Gasification_Model",
        "AffineDrift",
    }


@pytest.mark.unit
def test_missing_live_refs_fail_closed_for_stale_deletes() -> None:
    mod = _load()
    snapshot = {"repos": {"AffineDrift": _repo(live_refs=None, branches=[_branch("old/stale", STALE)])}}
    plan = mod.plan_prune(snapshot, now=NOW, dry_run=True)
    decision = plan["decisions"][0]
    assert decision["action"] == "keep"
    assert decision["reason"] == "live_refs_unknown"


@pytest.mark.unit
def test_dry_run_does_not_call_deleter() -> None:
    mod = _load()
    snapshot = {"repos": {"Tools": _repo(branches=[_branch("old/stale", STALE)])}}
    plan = mod.plan_prune(snapshot, now=NOW, dry_run=True)
    called: list[str] = []
    result = mod.apply_plan(plan, deleter=lambda repo, name: called.append(f"{repo}:{name}"))
    assert called == []
    assert result["deleted"] == []
    assert result["dry_run"] is True


@pytest.mark.unit
def test_apply_deletes_only_planned_names(tmp_path: Path) -> None:
    mod = _load()
    snapshot = {
        "repos": {
            "Tools": _repo(
                open_refs=["feat/open"],
                branches=[_branch("old/stale", STALE), _branch("feat/open", STALE)],
            )
        }
    }
    plan = mod.plan_prune(snapshot, now=NOW, dry_run=False)
    called: list[str] = []
    result = mod.apply_plan(plan, deleter=lambda repo, name: called.append(f"{repo}:{name}"))
    assert called == ["Tools:old/stale"]
    audit = tmp_path / "audit.json"
    mod.write_audit(audit, result)
    text = audit.read_text(encoding="utf-8")
    assert "old/stale" in text
    assert "feat/open" in text


@pytest.mark.unit
def test_workflow_is_weekly_dry_run_for_six_repos() -> None:
    text = _WORKFLOW.read_text(encoding="utf-8")
    for repo in (
        "UpstreamDrift",
        "Tools",
        "Runner_Dashboard",
        "Repository_Management",
        "Gasification_Model",
        "AffineDrift",
    ):
        assert repo in text
    assert "Repos outside that allowlist are excluded." in text
    assert "ubuntu-latest" not in text
    assert "d-sorg-fleet-bulk" in text
    assert scan_text(text) == []
    assert scan_text(_SCRIPT.read_text(encoding="utf-8")) == []
    policy = json.loads((_REPO / "config" / "workflow_runner_routing_policy.json").read_text(encoding="utf-8"))
    classified = [name for class_policy in policy["workflow_classes"].values() for name in class_policy["workflows"]]
    assert "safe-remote-branch-prune.yml" in classified
    assert "cron:" in text
    assert "timeout-minutes:" in text
    assert "cancel-in-progress: true" in text
    assert 'if [ "$APPLY" = "true" ]' in text
