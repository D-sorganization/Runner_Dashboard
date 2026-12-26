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


class Era001GateError(RuntimeError):
    """The gate could not resolve its diff scope; callers fail closed."""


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


def _run_git_checked(args: Sequence[str], cwd: Path) -> tuple[int, str]:
    try:
        result = subprocess.run(
            ["git", "-c", "core.quotepath=false", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        logger.error(f"git {' '.join(args)} failed to run: {exc}")
        return 2, ""
    if result.returncode != 0:
        logger.error(f"git {' '.join(args)} exited {result.returncode}: {result.stderr.strip()[:500]}")
    return result.returncode, result.stdout


def _run_git_text(args: Sequence[str], cwd: Path) -> str:
    code, stdout = _run_git_checked(args, cwd)
    return stdout if code == 0 else ""


def _unquote_git_path(target: str) -> str:
    """Decode a C-quoted git path (``\"b/backend/\\303\\251.py\"``) to its raw
    form; an unquoted path passes through unchanged."""
    if len(target) < 2 or not (target.startswith('"') and target.endswith('"')):
        return target
    body = target[1:-1]
    raw = bytearray()
    idx = 0
    while idx < len(body):
        ch = body[idx]
        if ch == "\\" and idx + 1 < len(body):
            nxt = body[idx + 1]
            escapes = {"n": 10, "t": 9, '"': 34, "\\": 92}
            if nxt in escapes:
                raw.append(escapes[nxt])
                idx += 2
                continue
            oct_digits = body[idx + 1 : idx + 4]
            if len(oct_digits) == 3 and all(c in "01234567" for c in oct_digits):
                raw.append(int(oct_digits, 8))
                idx += 4
                continue
            raw.extend(nxt.encode("utf-8"))
            idx += 2
            continue
        raw.extend(ch.encode("utf-8"))
        idx += 1
    return raw.decode("utf-8", errors="replace")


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
            target = _unquote_git_path(line[4:].strip())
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


def _committed_range(base_ref: str | None, cwd: Path) -> str | None:
    """Committed ``from..to`` range for an explicit scope, else None.

    An explicit base (or hook env range) wins over staged/working-tree
    diffs: a dirty tracked file must never shadow committed violations.
    An unresolvable explicit base raises ``Era001GateError`` (fail closed)
    instead of silently falling back to ``HEAD~1``.
    """
    env_from = os.environ.get("FLEET_HOOK_FROM_REF")
    env_to = os.environ.get("FLEET_HOOK_TO_REF")
    if env_from and env_to:
        return f"{env_from}..{env_to}"
    if base_ref:
        base = resolve_merge_base(base_ref, "HEAD", cwd=cwd)
        if not base:
            raise Era001GateError(f"cannot resolve merge-base for base ref {base_ref!r}")
        head_code, head_out = _run_git_checked(["rev-parse", "HEAD"], cwd)
        if head_code == 0 and head_out.strip() == base:
            # HEAD sits on the base tip (local run): the change set is the
            # tip commit itself, so diff its parent instead of an empty range.
            parent_code, _ = _run_git_checked(["rev-parse", "HEAD~1"], cwd)
            if parent_code != 0:
                raise Era001GateError(f"cannot resolve parent of HEAD for base ref {base_ref!r}")
            return "HEAD~1..HEAD"
        return f"{base}..HEAD"
    return None


def _diff_specs(base_ref: str | None, cwd: Path) -> Iterable[Sequence[str]]:
    """Yield git-diff argument sets: committed range first when explicit."""
    committed = _committed_range(base_ref, cwd)
    if committed:
        yield ["diff", *_GIT_DIFF_ARGS, committed]
        return
    yield ["diff", "--cached", *_GIT_DIFF_ARGS]
    yield ["diff", "HEAD", *_GIT_DIFF_ARGS]
    candidates = list(BASE_CANDIDATES)
    for candidate in candidates:
        base = resolve_merge_base(candidate, "HEAD", cwd=cwd)
        if base:
            yield ["diff", *_GIT_DIFF_ARGS, f"{base}..HEAD"]
    for candidate in candidates:
        yield ["diff", *_GIT_DIFF_ARGS, f"{candidate}...HEAD"]


def resolve_committed_changed_files(base_ref: str | None, cwd: Path) -> list[str]:
    """Changed files in the committed range for an explicit scope."""
    committed = _committed_range(base_ref, cwd)
    if not committed:
        raise Era001GateError("no committed range resolved")
    code, stdout = _run_git_checked(["diff", "--name-only", "--diff-filter=ACMR", committed], cwd)
    if code != 0:
        raise Era001GateError(f"git diff --name-only {committed} failed")
    return sorted({_unquote_git_path(line.strip()) for line in stdout.splitlines() if line.strip()})


def resolve_added_lines(base_ref: str | None = None, cwd: Path | None = None) -> dict[str, set[int]]:
    """Added line numbers per file; first non-empty diff wins.

    Raises ``Era001GateError`` when an explicit base cannot be resolved or
    its diff fails, so callers fail closed rather than reporting clean.
    """
    root = cwd or Path.cwd()
    explicit = _committed_range(base_ref, root) is not None
    for spec in _diff_specs(base_ref, root):
        code, stdout = _run_git_checked(spec, root)
        if code != 0:
            if explicit:
                raise Era001GateError(f"git {' '.join(spec)} failed")
            continue
        parsed = parse_added_lines(stdout)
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
    findings = [f for f in parsed if isinstance(f, dict)]
    if result.returncode == 1 and not findings:
        # Exit 1 means findings exist; empty output here is ruff failing to
        # run at all (e.g. not importable), never a clean gate.
        logger.error("ruff exited 1 with no findings; treating as a gate error")
        return 2, []
    return result.returncode, findings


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
    try:
        if files:
            candidate_files = list(files)
        elif base_ref or (os.environ.get("FLEET_HOOK_FROM_REF") and os.environ.get("FLEET_HOOK_TO_REF")):
            candidate_files = resolve_committed_changed_files(base_ref, base_dir)
        else:
            candidate_files = resolve_changed_files(base_ref=base_ref, cwd=base_dir)
    except Era001GateError as exc:
        logger.error(str(exc))
        print("::error::ERA001 diff gate could not resolve its diff scope.")
        return 0 if active_mode == "report" else 1
    checked = filter_python_files(
        candidate_files, root=base_dir, target_prefixes=ERA001_TARGET_PREFIXES, include_tests=False
    )
    if not checked:
        logger.info("No changed Python files to check for commented-out code.")
        return 0

    try:
        added = None if files else resolve_added_lines(base_ref=base_ref, cwd=base_dir)
    except Era001GateError as exc:
        logger.error(str(exc))
        print("::error::ERA001 diff gate could not resolve its diff scope.")
        return 0 if active_mode == "report" else 1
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
