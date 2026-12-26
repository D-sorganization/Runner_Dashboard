"""Guard: branch-protection.md must not duplicate the canonical gate table.

Issue #5388 was closed by #5393, which generates docs/ci-gate-status.md from
config/ci_gate_enforced_snapshot.json via scripts/ci/generate_ci_gate_status.py.
A second generator/table in docs/branch-protection.md mislabelled
intended-not-enforced contexts as blocking.
"""

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BRANCH_PROTECTION = REPO_ROOT / "docs" / "branch-protection.md"
CANONICAL_GENERATOR = REPO_ROOT / "scripts" / "ci" / "generate_ci_gate_status.py"
DUPLICATE_GENERATOR = REPO_ROOT / "scripts" / "render_gate_status_table.py"


def test_single_canonical_gate_status_generator() -> None:
    text = BRANCH_PROTECTION.read_text(encoding="utf-8")
    assert CANONICAL_GENERATOR.is_file()
    assert not DUPLICATE_GENERATOR.exists()
    assert "Do not duplicate required-check names here" in text
    assert "docs/ci-gate-status.md" in text or "(ci-gate-status.md)" in text
    assert "<!-- BEGIN GENERATED: gate-status -->" not in text
