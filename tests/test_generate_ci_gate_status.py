"""TDD tests for CI gate-status documentation generator and drift check (#5388)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.ci import generate_ci_gate_status as gen

REPO_ROOT = Path(__file__).resolve().parent.parent
RULES_CONFIG_PATH = REPO_ROOT / "config" / "ci_gate_rules.json"
GATE_STATUS_DOC = REPO_ROOT / "docs" / "ci-gate-status.md"


def _wf_yaml(name: str, job_id: str, events: tuple[str, ...]) -> str:
    ev_lines = "".join(f"  {ev}:\n" for ev in events)
    return f"name: {name}\non:\n{ev_lines}jobs:\n  {job_id}:\n    runs-on: ubuntu-latest\n"


def _write_fixture_repo(root: Path, *, rule_mode: str = "report-only") -> Path:
    wf_dir, cfg = root / ".github" / "workflows", root / "config"
    wf_dir.mkdir(parents=True)
    (cfg / "repository_rulesets").mkdir(parents=True)
    (root / "docs").mkdir(parents=True)
    policy = {
        "branch": "main",
        "require_branches_up_to_date": False,
        "required_contexts": [
            {"context": "quality-gate", "source_workflow": "CI Standard", "job_id": "quality-gate"},
            {"context": "detect-secrets", "source_workflow": "CI Secrets", "job_id": "detect-secrets"},
        ],
        "merge_queue": {"required": True, "parameters": {"merge_method": "SQUASH", "grouping_strategy": "ALLGREEN"}},
    }
    supp_rule = {
        "type": "required_status_checks",
        "parameters": {"required_status_checks": [{"context": "detect-secrets"}]},
    }
    rule_cfg = {"ci_gate_status_drift": {"mode": rule_mode, "description": "Drift", "issue": 5388}}
    (cfg / "required_status_checks_policy.json").write_text(json.dumps(policy), encoding="utf-8")
    (cfg / "repository_rulesets" / "required-status-checks-supplement.json").write_text(
        json.dumps({"rules": [supp_rule]}), encoding="utf-8"
    )
    (cfg / "ci_gate_rules.json").write_text(json.dumps({"schema_version": 1, "rules": rule_cfg}), encoding="utf-8")
    # Committed snapshot of live enforcement: only quality-gate is actually
    # blocking; detect-secrets is policy intent only (not yet applied).
    snapshot = {
        "schema_version": 1,
        "as_of": "2026-12-26",
        "enforced": {"quality-gate": "classic branch protection"},
    }
    (cfg / "ci_gate_enforced_snapshot.json").write_text(json.dumps(snapshot), encoding="utf-8")
    for fname, name, jid, evs in (
        ("ci-standard.yml", "CI Standard", "quality-gate", ("pull_request", "merge_group")),
        ("ci-secrets.yml", "CI Secrets", "detect-secrets", ("pull_request", "merge_group")),
        ("pr-body-lint.yml", "PR Body Lint", "lint", ("pull_request",)),
    ):
        (wf_dir / fname).write_text(_wf_yaml(name, jid, evs), encoding="utf-8")
    return root / "docs" / "ci-gate-status.md"


def test_clean_fixture_generates_deterministic_table_and_passes_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _write_fixture_repo(tmp_path, rule_mode="blocking")
    assert gen.main(["--write", "--repo-root", str(tmp_path)]) == 0
    first = out.read_text(encoding="utf-8")
    assert gen.main(["--write", "--repo-root", str(tmp_path)]) == 0
    assert out.read_text(encoding="utf-8") == first
    for tok in (
        "| `quality-gate`",
        "| `detect-secrets`",
        "blocking",
        "classic branch protection",
        "intended-not-enforced",
        "`PR Body Lint`",
        "report-only",
    ):
        assert tok in first
    capsys.readouterr()
    assert gen.main(["--check", "--repo-root", str(tmp_path), "--mode", "blocking"]) == 0
    assert gen.main(["--check", "--repo-root", str(tmp_path), "--mode", "report-only"]) == 0
    assert "clean" in capsys.readouterr().out.lower()


def test_drifted_fixture_fails_in_blocking_mode_and_warns_in_report_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _write_fixture_repo(tmp_path, rule_mode="report-only")
    assert gen.main(["--write", "--repo-root", str(tmp_path)]) == 0
    out.write_text(out.read_text(encoding="utf-8").replace("`quality-gate`", "`stale-gate`", 1), encoding="utf-8")

    capsys.readouterr()
    assert gen.main(["--check", "--repo-root", str(tmp_path)]) == 0
    err_ro = capsys.readouterr().err.lower()
    assert "drift" in err_ro and "report-only" in err_ro

    assert gen.main(["--check", "--repo-root", str(tmp_path), "--mode", "blocking"]) == 1
    err_blk = capsys.readouterr().err.lower()
    assert "drift" in err_blk and "blocking" in err_blk


def test_per_rule_toggle_precedence_and_contract_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_fixture_repo(tmp_path, rule_mode="report-only")
    rules_path = tmp_path / "config" / "ci_gate_rules.json"
    monkeypatch.delenv(gen.ENV_MODE_VAR, raising=False)
    assert gen.resolve_rule_mode(rules_path) == "report-only"
    monkeypatch.setenv(gen.ENV_MODE_VAR, "blocking")
    assert gen.resolve_rule_mode(rules_path) == "blocking"
    assert gen.resolve_rule_mode(rules_path, cli_mode="report-only") == "report-only"
    for bad in (True, False, 1, 0, float("nan"), float("inf"), "", "enforced", None):
        with pytest.raises((TypeError, ValueError)):
            gen.validate_mode(bad)
    with pytest.raises(ValueError):
        gen.resolve_rule_mode(rules_path, rule_id="nonexistent_rule")
    with pytest.raises(ValueError):
        gen.splice_document("missing markers", "body")


def test_unapplied_policy_entry_is_intended_not_enforced(tmp_path: Path) -> None:
    out = _write_fixture_repo(tmp_path, rule_mode="blocking")
    assert gen.main(["--write", "--repo-root", str(tmp_path)]) == 0
    text = out.read_text(encoding="utf-8")
    detect_row = next(line for line in text.splitlines() if "`detect-secrets`" in line)
    quality_row = next(line for line in text.splitlines() if "`quality-gate`" in line)
    assert "intended-not-enforced" in detect_row
    assert "blocking" in quality_row and "intended-not-enforced" not in quality_row
    assert "**Blocking required checks:** `1`" in text
    assert "**Intended but not currently enforced:** `1`" in text


def test_live_repo_gate_status_doc_is_fresh_and_linked() -> None:
    assert gen.REPO_ROOT == REPO_ROOT and RULES_CONFIG_PATH.is_file() and GATE_STATUS_DOC.is_file()
    res = gen.check_drift(REPO_ROOT)
    # Respect the resolved mode: report-only burn-in must not fail pytest on drift.
    if res.mode == "blocking":
        assert not res.drifted, f"docs/ci-gate-status.md is drifted:\n{res.diff}"
    bp = (REPO_ROOT / "docs/branch-protection.md").read_text(encoding="utf-8")
    assert "ci-gate-status.md" in bp and '"Require branches to be up to date before merging" must be enabled' not in bp
    assert "ci-gate-status.md" in (REPO_ROOT / "docs/agents/repository-guide.md").read_text(encoding="utf-8")
    assert "docs/ci-gate-status.md" in (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    ci_wf = (REPO_ROOT / ".github/workflows/ci-standard.yml").read_text("utf-8")
    assert "scripts/ci/generate_ci_gate_status.py --check" in ci_wf
