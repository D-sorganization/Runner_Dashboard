#!/usr/bin/env python3
"""Diff-scoped Ruff ERA001 (commented-out code) gate (issue #5385).

Runs ruff with exactly ERA001 selected over changed Python files and keeps only
findings on *newly added* lines, so pre-existing debt never fails the gate.
Toggle (``RD_ERA001_MODE`` env or ``--mode``): ``report`` = burn-in default,
GitHub warnings, exit 0; ``blocking`` = exit 1; unknown value = config error,
exit 2 before ruff runs. Explicit ``--files`` with no resolvable diff scan
every finding in those files.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

from scripts.run_mypy_diff import (
    BASE_CANDIDATES,
    DEFAULT_TARGET_PREFIXES,
    filter_python_files,
    resolve_changed_files,
    resolve_merge_base,
)

logger = logging.getLogger("run_era001_diff")

MODE_ENV_VAR = "RD_ERA001_MODE"
VALID_MODES = ("report", "blocking")
DEFAULT_MODE = "report"
# Test files are out of scope: fixtures legitimately contain commented code.
ERA001_TARGET_PREFIXES = DEFAULT_TARGET_PREFIXES + ("clients/", "staff/")

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_GIT_DIFF_ARGS = ("--unified=0", "--no-color")
_RUFF_ERA001_ARGS = ("check", "--isolated", "--no-cache", "--select", "ERA001", "--output-format", "json")


class Violation(NamedTuple):
    file: str
    row: int
    message: str


def resolve_mode(raw: str | None) -> str:
    """Normalise the toggle (DbC: two clean values). ``raw`` wins over
    ``RD_ERA001_MODE``; blank falls back to the report-only default; any
    other value raises ``ValueError``.
    """
    candidate = (raw or "").strip() or (os.environ.get(MODE_ENV_VAR) or "").strip()
    if not candidate:
        return DEFAULT_MODE
    normalised = candidate.lower()
    if normalised not in VALID_MODES:
        raise ValueError(f"{MODE_ENV_VAR}/--mode must be one of {VALID_MODES}, got {candidate!r}")
    return normalised


def _run_git_text(args: Sequence[str], cwd: Path) -> str:
    try:
        result = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
    except (subprocess.SubprocessError, OSError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def parse_added_lines(diff_text: str) -> dict[str, set[int]]:
    """Map each ``+++ b/<path>`` file in a unified diff to its added line numbers.
    With ``--unified=0`` every ``+`` line of hunk ``@@ -a,b +c,d @@`` falls in
    new-side range [c, c+d-1]; a missing count means one line, a zero count is
    a pure deletion, and ``+++ /dev/null`` contributes nothing.
    """
    added: dict[str, set[int]] = {}
    current: str | None = None
    for line in diff_text.splitlines():
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target.startswith("b/") and target != "b/dev/null":
                current = target[2:].replace("\\", "/").lstrip("./")
                added.setdefault(current, set())
            else:
                current = None
            continue
        if current is None or not line.startswith("@@ "):
            continue
        match = _HUNK_RE.match(line)
        if not match:
            continue
        start = int(match.group(1))
        count = int(match.group(2) or "1")
        if count > 0:
            added[current].update(range(start, start + count))
    return {path: rows for path, rows in added.items() if rows}


def _diff_specs(base_ref: str | None, cwd: Path) -> Iterable[Sequence[str]]:
    """Yield git-diff argument sets in resolve_changed_files' priority order."""
    env_from = os.environ.get("FLEET_HOOK_FROM_REF")
    env_to = os.environ.get("FLEET_HOOK_TO_REF")
    if env_from and env_to:
        yield ["diff", *_GIT_DIFF_ARGS, f"{env_from}..{env_to}"]
    yield ["diff", "--cached", *_GIT_DIFF_ARGS]
    yield ["diff", "HEAD", *_GIT_DIFF_ARGS]
    candidates: list[str] = [base_ref] if base_ref else list(BASE_CANDIDATES)
    for candidate in candidates:
        base = resolve_merge_base(candidate, "HEAD", cwd=cwd)
        if base:
            yield ["diff", *_GIT_DIFF_ARGS, f"{base}..HEAD"]
    for candidate in candidates:
        yield ["diff", *_GIT_DIFF_ARGS, f"{candidate}...HEAD"]
    yield ["diff", *_GIT_DIFF_ARGS, "HEAD~1..HEAD"]


def resolve_added_lines(base_ref: str | None = None, cwd: Path | None = None) -> dict[str, set[int]]:
    """Added line numbers per file for the change set; first non-empty diff wins."""
    root = cwd or Path.cwd()
    for spec in _diff_specs(base_ref, root):
        parsed = parse_added_lines(_run_git_text(spec, root))
        if parsed:
            return parsed
    return {}


def run_ruff_era001(files: Sequence[str], root: Path) -> tuple[int, list[dict[str, Any]]]:
    """Run ruff with exactly ERA001 selected under an isolated config. Exit
    codes >=2 or unparsable output are gate errors returned as (code>=2, [])
    so callers fail closed in blocking mode.
    """
    cmd = [sys.executable, "-m", "ruff", *_RUFF_ERA001_ARGS, *files]
    try:
        result = subprocess.run(
            cmd, cwd=root, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error(f"Failed to execute ruff: {exc}")
        return 2, []
    if result.returncode >= 2:
        logger.error(f"ruff exited with code {result.returncode}: {result.stdout.strip()[:500]}")
        return result.returncode, []
    try:
        parsed = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        logger.error(f"Could not parse ruff JSON output: {exc}")
        return 2, []
    if not isinstance(parsed, list):
        logger.error("Unexpected ruff output: expected a JSON list of findings")
        return 2, []
    return result.returncode, [f for f in parsed if isinstance(f, dict)]


def collect_violations(
    findings: Iterable[Mapping[str, Any]],
    added: Mapping[str, set[int]] | None,
    root: Path,
) -> list[Violation]:
    """Keep ERA001 findings on added lines only (added=None means every line).
    Findings without a positive-integer row, outside ``root``, or in a file the
    diff added nothing to are dropped.
    """
    violations: list[Violation] = []
    for finding in findings:
        if finding.get("code") != "ERA001" or not isinstance(finding.get("filename"), str):
            continue
        rel = os.path.relpath(str(finding["filename"]), root).replace("\\", "/")
        if rel.startswith("../") or (added is not None and rel not in added):
            continue
        location = finding.get("location")
        row = location.get("row") if isinstance(location, Mapping) else None
        if not isinstance(row, int) or isinstance(row, bool) or row < 1:
            continue
        if added is not None and row not in added[rel]:
            continue
        message = finding.get("message")
        violations.append(Violation(rel, row, str(message or "Found commented-out code")))
    return sorted(violations)


def emit_annotations(violations: Sequence[Violation], mode: str) -> None:
    kind = "error" if mode == "blocking" else "warning"
    for violation in violations:
        print(
            f"::{kind} file={violation.file},line={violation.row}::"
            f"ERA001 commented-out code in new lines (issue #5385): {violation.message}"
        )


def run_era001_diff(
    files: Sequence[str] | None = None,
    base_ref: str | None = None,
    mode: str | None = None,
    root: Path | None = None,
) -> int:
    """Execute the diff-scoped ERA001 gate; see the module docstring for exit codes."""
    base_dir = root or Path.cwd()
    active_mode = resolve_mode(mode)
    candidate_files = list(files) if files else resolve_changed_files(base_ref=base_ref, cwd=base_dir)
    checked = filter_python_files(
        candidate_files, root=base_dir, target_prefixes=ERA001_TARGET_PREFIXES, include_tests=False
    )
    if not checked:
        logger.info("No changed Python files to check for commented-out code.")
        return 0

    added = None if files else resolve_added_lines(base_ref=base_ref, cwd=base_dir)
    logger.info(f"Checking {len(checked)} changed Python file(s) for added commented-out code (mode: {active_mode}).")
    ruff_code, findings = run_ruff_era001(checked, base_dir)
    if ruff_code >= 2:
        print("::error::ERA001 diff gate could not run (ruff error).")
        return 0 if active_mode == "report" else 1

    violations = collect_violations(findings, added, root=base_dir)
    if not violations:
        logger.info("ERA001 diff gate clean: no commented-out code on added lines.")
        return 0
    emit_annotations(violations, active_mode)
    if active_mode == "report":
        logger.info(f"ERA001 report-only burn-in: {len(violations)} violation(s) annotated, not blocking.")
        return 0
    logger.error(f"ERA001 blocking mode: {len(violations)} violation(s) on added lines.")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the diff-scoped Ruff ERA001 commented-out-code gate.")
    parser.add_argument("files", nargs="*", help="Explicit files to scan (skips diff resolution entirely).")
    parser.add_argument("--base-ref", help="Base branch to diff against (e.g. origin/main).")
    parser.add_argument("--mode", choices=None, help=f"report|blocking; overrides {MODE_ENV_VAR} (default: report).")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    try:
        active_mode = resolve_mode(args.mode)
    except ValueError as exc:
        print(f"::error::{exc}")
        return 2
    return run_era001_diff(base_ref=args.base_ref, mode=active_mode, files=args.files or None)


if __name__ == "__main__":
    raise SystemExit(main())
