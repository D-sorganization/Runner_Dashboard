#!/usr/bin/env python3
"""Diff-only unlinked HACK/WORKAROUND comment scanner (Runner_Dashboard#5387).

Newly added Python comments admitting a workaround (HACK/WORKAROUND/KLUDGE/
DO NOT TOUCH) must link a GitHub issue, e.g. ``# WORKAROUND(#1234): why``.
Real ``tokenize`` COMMENT tokens on diff-added lines only, so string literals
and docstrings that mention the tokens never match. ``--report-only``
(burn-in) makes violations advisory exit 0 + ``::warning``; enforced
violations exit 1; tool errors always exit 2, never blurred.
"""

from __future__ import annotations

import argparse
import io
import re
import sys
import tokenize
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

RULES: dict[str, re.Pattern[str]] = {
    "hack": re.compile(r"\bHACK\b"),
    "workaround": re.compile(r"\bWORKAROUND\b"),
    "kludge": re.compile(r"\bKLUDGE\b"),
    "do_not_touch": re.compile(r"\bDO[ \t]+NOT[ \t]+TOUCH\b"),
}
LINK_RE = re.compile(r"#[1-9]\d*")

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_FILE_HEADER_PREFIXES = ("diff --git ", "--- ", "index ", "new file", "deleted file", "rename ", "similarity ")


@dataclass(frozen=True)
class Violation:
    """One unlinked marker comment on an added line."""

    path: str
    line: int
    rule: str


@dataclass(frozen=True)
class ScanResult:
    """Violations plus files the scanner could not honestly read or tokenize."""

    violations: tuple[Violation, ...]
    unparseable: tuple[str, ...] = ()
    unreadable: tuple[str, ...] = ()

    def outcome(self, report_only: bool) -> str:
        if self.unparseable or self.unreadable:
            return "error"
        if not self.violations:
            return "pass"
        return "warning" if report_only else "failure"


def _require_str(value: object, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise TypeError(f"{name} must be str, got {type(value).__name__}")
    return value


def parse_added_lines(diff_text: str) -> dict[str, set[int]]:
    """Map each added ``.py`` path to its added new-file line numbers.

    Only '+' lines inside hunks count: file-header lines can never fabricate
    an added line, so removed files and removed lines produce no findings.
    """
    diff_text = _require_str(diff_text, "diff_text")
    added: dict[str, set[int]] = {}
    current: str | None = None
    hunk_open = False
    new_line = 0
    for raw in diff_text.splitlines():
        if raw.startswith("@@"):
            match = _HUNK_RE.match(raw)
            if match is None:
                raise ValueError(f"unrecognized hunk header: {raw!r}")
            new_line = int(match.group(1))
            hunk_open = True
            continue
        if raw.startswith("+++ b/"):
            candidate = raw[len("+++ b/") :]
            keep = candidate.endswith(".py") and candidate != "/dev/null"
            current = candidate if keep else None
            if keep:
                added.setdefault(candidate, set())
            hunk_open = False
            continue
        if raw.startswith(_FILE_HEADER_PREFIXES):
            current = None
            hunk_open = False
            continue
        if not hunk_open:
            continue
        if raw.startswith("+"):
            if current is not None:
                added[current].add(new_line)
            new_line += 1
        elif raw.startswith("-") or raw.startswith("\\"):
            continue
        else:
            new_line += 1
    return {path: lines for path, lines in added.items() if lines}


def _validated_lines(added_lines: Iterable[int]) -> set[int]:
    if isinstance(added_lines, (str, bytes)) or isinstance(added_lines, bool):
        raise TypeError("added_lines must be an iterable of int")
    lines: set[int] = set()
    for value in added_lines:
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"added_lines must contain int, got {type(value).__name__}")
        if value < 1:
            raise ValueError(f"line numbers are 1-based, got {value}")
        lines.add(value)
    return lines


def find_unlinked_comments(
    source: str,
    added_lines: Iterable[int],
    active_rules: Mapping[str, re.Pattern[str]],
) -> list[tuple[int, str]]:
    """Return (line, rule) for COMMENT tokens on added lines that lack a link.

    Tokenization errors propagate: an unparseable source is a tool error.
    """
    source = _require_str(source, "source")
    lines = _validated_lines(added_lines)
    findings: list[tuple[int, str]] = []
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type != tokenize.COMMENT or token.start[0] not in lines:
            continue
        text = token.string
        if LINK_RE.search(text):
            continue
        for rule_id, pattern in active_rules.items():
            if pattern.search(text):
                findings.append((token.start[0], rule_id))
    return sorted(findings)


def resolve_rules(specs: Iterable[str]) -> dict[str, bool]:
    """Apply ``--rule name=on|off`` toggles to the default all-on rule set."""
    if isinstance(specs, (str, bytes)):
        raise TypeError("specs must be an iterable of str, not a single string")
    active = dict.fromkeys(RULES, True)
    for spec in specs:
        _require_str(spec, "rule spec")
        name, sep, value = spec.partition("=")
        if not sep or name not in RULES or value not in {"on", "off"}:
            raise ValueError(f"malformed rule spec {spec!r}; expected one of {sorted(RULES)} with =on|off")
        active[name] = value == "on"
    return active


def scan(
    diff_text: str,
    read_source: Callable[[str], str],
    active_rules: Mapping[str, bool] | None = None,
) -> ScanResult:
    """Scan every added ``.py`` line for unlinked marker comments.

    ``read_source(path)`` returns head-revision text; OSError is reported.
    """
    added = parse_added_lines(diff_text)
    enabled = active_rules if active_rules is not None else dict.fromkeys(RULES, True)
    if any(not isinstance(flag, bool) for flag in enabled.values()):
        raise TypeError("active_rules values must be bool")
    patterns = {name: RULES[name] for name, on in enabled.items() if on and name in RULES}
    violations: list[Violation] = []
    unparseable: list[str] = []
    unreadable: list[str] = []
    for path, lines in sorted(added.items()):
        try:
            source = read_source(path)
        except OSError:
            unreadable.append(path)
            continue
        try:
            findings = find_unlinked_comments(source, lines, patterns)
        except (tokenize.TokenError, IndentationError, SyntaxError, ValueError):
            unparseable.append(path)
            continue
        violations.extend(Violation(path=path, line=line, rule=rule) for line, rule in findings)
    return ScanResult(tuple(violations), tuple(unparseable), tuple(unreadable))


def _emit(result: ScanResult, report_only: bool) -> int:
    outcome = result.outcome(report_only=report_only)
    summary = (
        f"unlinked-comments outcome={outcome} violations={len(result.violations)} "
        f"unparseable={len(result.unparseable)} unreadable={len(result.unreadable)} report_only={report_only}"
    )
    if outcome == "error":
        for kind, paths in (("unparseable", result.unparseable), ("unreadable", result.unreadable)):
            for path in paths:
                print(f"::error::unlinked-comments path={path} kind={kind} (not a silent pass)", file=sys.stderr)
        print(f"::error::{summary}", file=sys.stderr)
        return 2
    if outcome == "pass":
        print(summary)
        return 0
    annotation, stream = ("warning", sys.stdout) if report_only else ("error", sys.stderr)
    for violation in result.violations:
        print(
            f"::{annotation} file={violation.path},line={violation.line}::"
            f"unlinked-comments rule={violation.rule} link='#<issue>' "
            f"path={violation.path} line={violation.line}",
            file=stream,
        )
    suffix = " (report-only advisory, not a merge gate)" if report_only else ""
    print(f"::{annotation}::{summary}{suffix}", file=stream)
    return 0 if report_only else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--diff-file", default="-", help="unified diff file, '-' for stdin")
    parser.add_argument("--root", default=".", help="directory holding the head-revision sources")
    parser.add_argument("--rule", action="append", default=[], dest="rules", metavar="NAME=on|off")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--report-only", action="store_true", default=True)
    mode.add_argument("--no-report-only", action="store_false", dest="report_only")
    args = parser.parse_args(argv)

    try:
        active = resolve_rules(args.rules)
    except (TypeError, ValueError) as exc:
        print(f"::error::unlinked-comments outcome=error kind=rule_spec detail={exc}", file=sys.stderr)
        return 2
    try:
        if args.diff_file == "-":
            diff_text = sys.stdin.read()
        else:
            diff_text = Path(args.diff_file).read_text(encoding="utf-8")
    except OSError as exc:
        print(f"::error::unlinked-comments outcome=error kind=diff_unreadable detail={exc}", file=sys.stderr)
        return 2
    root = Path(args.root)
    try:
        result = scan(diff_text, lambda path: (root / path).read_text(encoding="utf-8"), active)
    except (TypeError, ValueError):
        print("::error::unlinked-comments outcome=error kind=contract_violation", file=sys.stderr)
        return 2
    return _emit(result, args.report_only)


if __name__ == "__main__":
    raise SystemExit(main())
