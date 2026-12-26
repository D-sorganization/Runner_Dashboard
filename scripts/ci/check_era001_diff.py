#!/usr/bin/env python3
"""Diff-only Ruff ERA001 gate for newly added Python lines.

Runs ``ruff check --select ERA001`` over the Python files a change adds lines
to, keeps only findings that start on an added line, and reports them. The
gate ships report-only during the burn-in and blocks only when
``config/era001_gate.json`` (or ``--mode`` / ``ERA001_GATE_MODE``) says
``blocking``.

Exit codes: 0 = no new findings or report-only, 1 = new findings in blocking
mode, 2 = the gate could not run (that is never treated as green).

Tracking: issue #5385 (epic #5384).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

MODES = ("report-only", "blocking")
ENV_MODE = "ERA001_GATE_MODE"
RULE = "ERA001"
EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_GATE_ERROR = 2


class GateError(RuntimeError):
    """The gate could not produce a verdict; callers must not read it as green."""


@dataclass(frozen=True)
class Finding:
    """One ERA001 finding on the new side of the diff."""

    path: str
    line: int
    message: str


def load_config(path: Path) -> dict[str, object]:
    """Read the gate configuration.

    Precondition: none; a missing or unreadable file is a gate error.
    Postcondition: returns a dict whose ``mode`` is one of ``MODES``.
    """
    try:
        config = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise GateError(f"era001 gate config unreadable: {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise GateError(f"era001 gate config is not JSON: {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise GateError(f"era001 gate config must be a JSON object: {path}")
    if "schema_version" in config:
        schema_version = config["schema_version"]
        if isinstance(schema_version, bool) or not isinstance(schema_version, int) or schema_version != 1:
            raise GateError(f"era001 gate config schema_version must be integer 1: {schema_version!r}")
    resolve_mode(None, None, config)
    return config


def resolve_mode(cli_mode: str | None, env_mode: str | None, config: dict[str, object]) -> str:
    """Pick the gate mode: CLI flag, then env override, then config file.

    Postcondition: returns one of ``MODES`` or raises ``GateError``.
    """
    for source, mode in (("--mode", cli_mode), (ENV_MODE, env_mode), ("config", config.get("mode"))):
        if mode is None:
            continue
        if not isinstance(mode, str) or mode not in MODES:
            raise GateError(f"unknown era001 gate mode {mode!r} from {source}; expected one of {', '.join(MODES)}")
        return mode
    raise GateError(f"no era001 gate mode configured; expected {', '.join(MODES)}")


def _validate_revision(name: str, value: str) -> str:
    """Reject empty, whitespace-only, non-string, or option-like git revisions."""
    if not isinstance(value, str):
        raise GateError(f"era001 gate requires a string {name} revision; got {type(value).__name__}")
    stripped = value.strip()
    if not stripped:
        raise GateError(f"era001 gate requires a non-empty {name} revision")
    if stripped.startswith("-"):
        raise GateError(f"era001 gate {name} revision must not start with '-': {value!r}")
    return stripped


def git_diff(repo: Path, base: str, head: str) -> str:
    """Return the zero-context unified diff of Python files between base and head.

    Precondition: ``base`` and ``head`` are non-empty, non-option git revisions.
    Postcondition: raises ``GateError`` when git cannot produce the diff, so a
    missing or empty base ref never reads as "nothing to check".
    """
    base_rev = _validate_revision("base", base)
    head_rev = _validate_revision("head", head)
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                "core.quotepath=false",
                "diff",
                "--no-color",
                "--no-ext-diff",
                "--unified=0",
                f"{base_rev}...{head_rev}",
                "--",
                "*.py",
            ],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise GateError(f"git diff {base_rev}...{head_rev} could not run: {exc}") from exc
    if result.returncode != 0:
        raise GateError(f"git diff {base_rev}...{head_rev} failed: {result.stderr.strip()}")
    return result.stdout


def parse_added_lines(patch: str) -> dict[str, frozenset[int]]:
    """Map each changed Python path to the line numbers the patch adds.

    Postcondition: only ``*.py`` targets on the new side appear, deletion
    targets (``/dev/null``) are dropped, and removed lines do not advance the
    new-side counter.
    """
    added: dict[str, set[int]] = {}
    current: str | None = None
    in_hunk = False
    new_line = 0
    for raw in patch.split("\n"):
        line = raw[:-1] if raw.endswith("\r") else raw
        if line.startswith("diff --git "):
            current = None
            in_hunk = False
        elif not in_hunk and line.startswith("+++ "):
            target = line[len("+++ ") :].strip()
            if target.startswith('"') or target.endswith('"'):
                raise GateError(f"quoted diff path header is unsupported: {line!r}")
            if target.startswith("b/"):
                target = target[2:]
            if target == "/dev/null" or not target.endswith(".py"):
                current = None
            else:
                current = target
                added.setdefault(target, set())
        elif current is None:
            continue
        elif line.startswith("@@ "):
            in_hunk = True
            new_line = _hunk_new_start(line)
        elif in_hunk and line.startswith("+"):
            added[current].add(new_line)
            new_line += 1
        elif in_hunk and (line.startswith(" ") or line == ""):
            new_line += 1
        # "-" (removed) and "\\" (no-newline marker) leave the new side alone.
    return {path: frozenset(lines) for path, lines in added.items()}


def _hunk_new_start(header: str) -> int:
    """Return the first new-side line number of a ``@@ -a,b +c,d @@`` header."""
    try:
        new_range = header.split("+", 1)[1].split(" ", 1)[0]
        return int(new_range.split(",", 1)[0])
    except (IndexError, ValueError) as exc:
        raise GateError(f"unparseable hunk header: {header!r}") from exc


def _ruff_command() -> list[str]:
    """Resolve a runnable ruff, preferring the one on PATH."""
    override = os.environ.get("ERA001_GATE_RUFF")
    if override:
        return [override]
    found = shutil.which("ruff")
    if found:
        return [found]
    raise GateError("ruff is not on PATH; install the pinned ruff before running the era001 gate")


def run_ruff(paths: Sequence[str], repo: Path) -> list[Finding]:
    """Run ruff ERA001 over ``paths`` (relative to ``repo``) and return findings.

    Postcondition: ruff problems exit 0/1; anything else raises ``GateError``.
    """
    if not paths:
        return []
    try:
        result = subprocess.run(
            [*_ruff_command(), "check", "--no-cache", "--select", RULE, "--output-format", "json", "--", *paths],
            cwd=repo,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except (OSError, UnicodeDecodeError) as exc:
        raise GateError(f"ruff {RULE} could not run: {exc}") from exc
    if result.returncode not in (0, 1):
        raise GateError(f"ruff {RULE} failed (exit {result.returncode}): {result.stderr.strip()}")
    try:
        payload = json.loads(result.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise GateError(f"ruff {RULE} output is not JSON: {exc}") from exc
    root = repo.resolve()
    findings = []
    for item in payload:
        if item.get("code") != RULE:
            continue
        name = Path(item["filename"])
        path = name.resolve().relative_to(root) if name.is_absolute() else name
        findings.append(Finding(path=path.as_posix(), line=int(item["location"]["row"]), message=item["message"]))
    return findings


def select_new_findings(findings: Sequence[Finding], added: dict[str, frozenset[int]]) -> list[Finding]:
    """Keep findings whose start line the diff adds."""
    return [finding for finding in findings if finding.line in added.get(finding.path, frozenset())]


def render_report(
    findings: Sequence[Finding],
    mode: str,
    changed_files: int,
    *,
    github_actions: bool,
) -> list[str]:
    """Render one line per finding plus a summary line.

    Postcondition: annotations are ``::warning`` in report-only mode and
    ``::error`` in blocking mode; plain ``path:line`` lines otherwise.
    """
    level = "error" if mode == "blocking" else "warning"
    lines = []
    for finding in findings:
        detail = f"{finding.message} (commented-out code; add a rationale or delete it)"
        if github_actions:
            lines.append(f"::{level} file={finding.path},line={finding.line},title={RULE}::{detail}")
        else:
            lines.append(f"{finding.path}:{finding.line}: {RULE} {detail}")
    lines.append(f"era001 diff-only gate: mode={mode} findings={len(findings)} changed_files={changed_files}")
    return lines


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository root (default: .)")
    parser.add_argument("--base", required=True, help="base revision (the PR or merge-group base sha)")
    parser.add_argument("--head", default="HEAD", help="head revision (default: HEAD)")
    parser.add_argument("--config", type=Path, default=Path("config/era001_gate.json"), help="gate config path")
    parser.add_argument("--mode", choices=MODES, help="override the configured mode")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the gate; see the module docstring for the exit-code contract."""
    args = _parse_args(argv)
    config_path = args.config if args.config.is_absolute() else args.repo / args.config
    try:
        config = load_config(config_path)
        mode = resolve_mode(args.mode, os.environ.get(ENV_MODE), config)
        added = parse_added_lines(git_diff(args.repo, args.base, args.head))
        targets = sorted(path for path, lines in added.items() if lines and (args.repo / path).is_file())
        findings = select_new_findings(run_ruff(targets, args.repo), added)
    except GateError as exc:
        print(f"era001 gate error: {exc}", file=sys.stderr)
        return EXIT_GATE_ERROR

    github_actions = os.environ.get("GITHUB_ACTIONS", "").lower() == "true"
    for line in render_report(findings, mode, len(targets), github_actions=github_actions):
        print(line)
    if findings and mode == "blocking":
        return EXIT_FINDINGS
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
