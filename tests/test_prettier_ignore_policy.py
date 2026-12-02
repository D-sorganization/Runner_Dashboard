"""Guard: machine-managed content is prettier-ignored, not reformatted (#4393).

The prettier pre-push hook judged captured payloads, vendored skill files and
regenerated docs as formatting drift: every push whose range contained one was
rejected over bytes no human authored, reformatting captures would shift the
line anchors stored in ``.secrets.baseline``, and regenerated files drift
again on the next generation. ``.prettierignore`` keeps them out of the hook.
This test fails if a rule disappears or loses its justification.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# rule -> a tracked witness path that the rule must keep matching
MUST_IGNORE = {
    "tests/fixtures/": "tests/fixtures/review_arm_replay_7d.json",
    "tests/deploy/fixtures/": "tests/deploy/fixtures/4ece23d_check_runs.json",
    "frontend/src/**/__fixtures__/": "frontend/src/pages/DeliveryMetrics/__fixtures__/summary.json",
    "docs/codemap/": "docs/codemap/freshness-report.json",
    "docs/codemap.md": "docs/codemap.md",
    "scripts/rd_unlabeled_issue_labels.json": "scripts/rd_unlabeled_issue_labels.json",
    "docs/agents/rd-barb-state.md": "docs/agents/rd-barb-state.md",
}


def _ignore_rules() -> set[str]:
    text = (REPO_ROOT / ".prettierignore").read_text(encoding="utf-8")
    return {line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")}


def _rule_regex(rule: str) -> re.Pattern[str]:
    """Minimal gitignore translation for the exact forms used in MUST_IGNORE.

    ``**/`` spans zero or more directories; a trailing ``/`` means "everything
    below". Literal rules match the path exactly.
    """
    body = "(?:[^/]*/)*".join(re.escape(part) for part in rule.split("**/"))
    return re.compile(body + ".*$" if rule.endswith("/") else body + "$")


def _tracked_files() -> set[str]:
    out = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "ls-files"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return {line.strip() for line in out.stdout.splitlines() if line.strip()}


def test_machine_managed_witnesses_are_prettier_ignored() -> None:
    rules = _ignore_rules()
    tracked = _tracked_files()
    missing = []
    for rule, witness in sorted(MUST_IGNORE.items()):
        if rule not in rules:
            missing.append(f"rule {rule!r} absent from .prettierignore")
        elif witness not in tracked:
            missing.append(f"witness {witness} is not tracked (rename/delete? fix the guard)")
        elif not _rule_regex(rule).match(witness):
            missing.append(f"rule {rule!r} no longer matches {witness}")
    assert not missing, "\n".join(missing)


def test_ignore_justifications_are_pinned_to_the_sources() -> None:
    """Each exempted path still declares the machine writer that exempts it."""
    report = json.loads((REPO_ROOT / "docs/codemap/freshness-report.json").read_text(encoding="utf-8"))
    assert report.get("refresh_command") == "python scripts/codemap_refresh.py"
    assert Path("docs/codemap/repo-map.md").exists()

    barb_state = (REPO_ROOT / "docs/agents/rd-barb-state.md").read_text(encoding="utf-8")
    assert "Single writer" in barb_state

    script = (REPO_ROOT / "scripts/apply_rd_issue_labels.sh").read_text(encoding="utf-8")
    assert "rd_unlabeled_issue_labels.json" in script
