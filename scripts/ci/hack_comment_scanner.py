"""Diff-only scanner for unlinked HACK/WORKAROUND/KLUDGE/DO NOT TOUCH comments.

Phase 1.3 of the executable-guardrails epic (#5384). It reads a unified diff,
keeps only the lines a change adds, and inspects the real comment tokens of the
resulting Python files (via ``tokenize``, so string literals and docstrings are
never mistaken for comments). A marker comment is a finding unless the same
comment links a GitHub issue (``#1234``, ``issues/1234`` or an issue URL).

Report-only during the two-week burn-in (#5387): findings print as GitHub
warnings and the exit status stays 0 unless ``--strict`` is passed. Each marker
rule can be toggled off with ``--disable``.
"""

from __future__ import annotations

import argparse
import codecs
import io
import os
import re
import sys
import tokenize
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

MARKER_RULES: tuple[str, ...] = ("HACK", "WORKAROUND", "KLUDGE", "DO NOT TOUCH")

PYTHON_SUFFIXES = (".py", ".pyi")

# A marker is linked when the same comment names a GitHub issue: #1234,
# issues/1234, or a full issue URL.
ISSUE_REFERENCE = re.compile(r"(?:#\d+\b|\bissues/\d+\b|github\.com/[\w.-]+/[\w.-]+/issues/\d+)")


@dataclass(frozen=True)
class Finding:
    """One unlinked marker comment on an added line."""

    rule: str
    path: str
    line: int
    comment: str

    def annotation(self) -> str:
        # A decoded Git filename may contain newlines and property delimiters.
        path = self.path.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        path = path.replace(":", "%3A").replace(",", "%2C")
        return f"::warning file={path},line={self.line}::unlinked {self.rule} comment: {self.comment.strip()}"


def marker_pattern(rule: str) -> re.Pattern[str]:
    """Match a rule's words case-insensitively, allowing any spacing between them."""
    words = r"\s+".join(re.escape(word) for word in rule.split())
    return re.compile(rf"\b{words}\b", re.IGNORECASE)


_MARKER_PATTERNS = {rule: marker_pattern(rule) for rule in MARKER_RULES}


def unlinked_markers(comment: str, enabled_rules: Iterable[str] = MARKER_RULES) -> tuple[str, ...]:
    """Return the enabled markers named in ``comment`` when it links no issue."""
    if ISSUE_REFERENCE.search(comment):
        return ()
    enabled = set(enabled_rules)
    return tuple(rule for rule in MARKER_RULES if rule in enabled and _MARKER_PATTERNS[rule].search(comment))


def comment_tokens(source: str) -> Iterator[tuple[int, str]]:
    """Yield ``(line, text)`` for every real comment token in ``source``."""
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT:
            yield token.start[0], token.string


_HUNK_HEADER = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def _new_path(header: str) -> str | None:
    """Decode Git's C-quoted filename bytes and keep only checkout-relative paths."""
    target = header[4:].partition("\t")[0]
    if target.startswith('"'):
        if not target.endswith('"'):
            return None
        try:
            target = os.fsdecode(codecs.escape_decode(os.fsencode(target[1:-1]))[0])
        except ValueError:
            return None
    path = target.removeprefix("b/")
    if not path or "\0" in path or Path(path).anchor or ".." in Path(path).parts:
        return None
    return path


def added_lines(diff_text: str) -> dict[str, set[int]]:
    """Count only new-side lines in a hunk. A header-like addition is still source."""
    result: dict[str, set[int]] = {}
    path: str | None = None
    new_line = remaining = 0
    for raw in diff_text.split("\n"):
        raw = raw.removesuffix("\r")
        if raw.startswith("diff --git "):
            path = None
            remaining = 0
        elif not remaining and raw.startswith("+++ "):
            path = _new_path(raw)
            if path is not None:
                result.setdefault(path, set())
        elif header := _HUNK_HEADER.match(raw):
            new_line = int(header.group(1))
            remaining = int(header.group(2) or "1")
        elif remaining and raw.startswith(("+", " ")):
            if path is not None and raw.startswith("+"):
                result[path].add(new_line)
            new_line += 1
            remaining -= 1
        # '-' lines and "\ No newline at end of file" leave the new side alone.
    return result


def _warn_to_stderr(message: str) -> None:
    print(f"hack-comment-scanner: {message}", file=sys.stderr)


def scan_diff(
    diff_text: str,
    repo_root: Path,
    enabled_rules: Iterable[str] = MARKER_RULES,
    warn: Callable[[str], None] = _warn_to_stderr,
) -> list[Finding]:
    """Scan the added Python lines of ``diff_text`` against the checkout at ``repo_root``."""
    enabled = tuple(enabled_rules)
    findings: list[Finding] = []
    for path, added in sorted(added_lines(diff_text).items()):
        if not path.endswith(PYTHON_SUFFIXES) or not added:
            continue
        try:
            source = (Path(repo_root) / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            warn(f"{path}: skipped ({exc})")
            continue
        file_findings: list[Finding] = []
        try:
            for line, comment in comment_tokens(source):
                if line in added:
                    file_findings.extend(
                        Finding(rule, path, line, comment) for rule in unlinked_markers(comment, enabled)
                    )
        except (tokenize.TokenError, IndentationError, SyntaxError) as exc:
            warn(f"{path}: skipped ({exc})")
            continue
        findings.extend(file_findings)
    return findings


def normalise_rule(value: str) -> str:
    """Accept ``hack``, ``do-not-touch`` or the exact marker spelling."""
    key = " ".join(value.replace("-", " ").replace("_", " ").upper().split())
    if key not in MARKER_RULES:
        raise argparse.ArgumentTypeError(f"unknown rule {value!r}; choose from {', '.join(MARKER_RULES)}")
    return key


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Report unlinked HACK/WORKAROUND/KLUDGE/DO NOT TOUCH comments on added lines."
    )
    parser.add_argument("--diff", default="-", help="unified diff file, or - to read stdin (default)")
    parser.add_argument(
        "--repo-root",
        default=".",
        help="checkout the diff's new-side paths resolve against (default: .)",
    )
    parser.add_argument(
        "--disable",
        action="append",
        default=[],
        type=normalise_rule,
        metavar="RULE",
        help="turn one marker rule off; repeatable (HACK, WORKAROUND, KLUDGE, DO NOT TOUCH)",
    )
    parser.add_argument("--strict", action="store_true", help="exit 1 when findings exist (burn-in is report-only)")
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None, stdin: TextIO | None = None) -> int:
    args = parse_args(argv)
    stdin = sys.stdin if stdin is None else stdin
    if args.diff == "-":
        diff_text = stdin.read()
    else:
        diff_text = Path(args.diff).read_text(encoding="utf-8")
    disabled = set(args.disable)
    enabled = tuple(rule for rule in MARKER_RULES if rule not in disabled)
    findings = scan_diff(diff_text, Path(args.repo_root), enabled)
    for finding in findings:
        print(finding.annotation())
    files = sorted({finding.path for finding in findings})
    mode = "strict" if args.strict else "report-only"
    print(
        f"hack-comment-scanner: {len(findings)} finding(s) in {len(files)} file(s); "
        f"rules enabled: {', '.join(enabled) or 'none'} ({mode})"
    )
    return 1 if args.strict and findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
