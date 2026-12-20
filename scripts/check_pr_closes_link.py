#!/usr/bin/env python3
"""Report-only Closes-link check for feat:/fix: PRs (Runner_Dashboard#5179).

Contract: title/body/labels/author/event in, verdict out. Non-string or
bool inputs are rejected with TypeError. merge_group is a no-op pass.
Rollout is report-only: the workflow passes --report-only so a failing
verdict annotates instead of blocking.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable

EXEMPT_PREFIXES = frozenset(
    {
        "build",
        "chore",
        "ci",
        "docs",
        "meta",
        "perf",
        "refactor",
        "release",
        "revert",
        "style",
        "test",
    }
)
GATED_PREFIXES = frozenset({"feat", "fix"})
WAIVER_LABEL = "closes-waiver"
BOT_AUTHORS = frozenset({"dependabot", "renovate"})

_TITLE_RE = re.compile(r"^\s*([A-Za-z]+)(?:\([^)]*\))?!?:")
# Issue numbers are positive integers with no leading zero (#0 / #01 are not links).
_TARGET = r"(?:https?://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*|(?:[\w.-]+/[\w.-]+)?#[1-9]\d*)"
_CLOSING_RE = re.compile(
    r"\b(?:close(?:s|d)?|fix(?:es|ed)?|resolve(?:s|d)?)\b:?\s+(?:" + _TARGET + r")",
    re.IGNORECASE,
)
_REFS_RE = re.compile(r"\brefs?\b:?\s+(?:" + _TARGET + r")", re.IGNORECASE)


@dataclass(frozen=True)
class Verdict:
    """Outcome of the Closes-link evaluation."""

    passed: bool
    reason: str
    has_closing_link: bool = False
    has_refs_link: bool = False


def _require_str(value: object, name: str) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise TypeError(f"{name} must be str, got {type(value).__name__}")
    return value


def _validate_labels(labels: Iterable[str]) -> tuple[str, ...]:
    if isinstance(labels, (str, bytes)) or isinstance(labels, bool):
        raise TypeError("labels must be an iterable of str, not a single string")
    try:
        items = tuple(labels)
    except TypeError as exc:
        raise TypeError("labels must be an iterable of str") from exc
    for item in items:
        _require_str(item, "label")
    return items


def _is_bot(author: str | None) -> bool:
    if author is None:
        return False
    return author.removesuffix("[bot]").strip().lower() in BOT_AUTHORS


def evaluate_pr_closes_link(
    title: str,
    body: str,
    labels: Iterable[str],
    author: str | None = None,
    event_name: str | None = None,
) -> Verdict:
    """Evaluate whether a PR satisfies the Closes-link rule.

    Raises:
        TypeError: if title/body are not str, labels is not an iterable
            of str, or author/event_name is neither str nor None.
    """
    title = _require_str(title, "title")
    body = _require_str(body, "body")
    label_tuple = _validate_labels(labels)
    if author is not None:
        _require_str(author, "author")
    if event_name is not None:
        _require_str(event_name, "event_name")

    normalized = body.replace("\r\n", "\n").replace("\r", "\n")
    has_closing = bool(_CLOSING_RE.search(normalized))
    has_refs = bool(_REFS_RE.search(normalized))

    if event_name == "merge_group":
        return Verdict(True, "merge_group", has_closing, has_refs)
    if _is_bot(author):
        return Verdict(True, "bot", has_closing, has_refs)

    match = _TITLE_RE.match(title)
    prefix = match.group(1).lower() if match else ""
    if prefix in EXEMPT_PREFIXES:
        return Verdict(True, "exempt_prefix", has_closing, has_refs)
    if prefix not in GATED_PREFIXES:
        return Verdict(True, "not_gated", has_closing, has_refs)
    if has_closing:
        return Verdict(True, "closing_link", has_closing, has_refs)
    if WAIVER_LABEL in {label.strip().lower() for label in label_tuple}:
        return Verdict(True, "closes_waiver", has_closing, has_refs)
    reason = "refs_only_no_waiver" if has_refs else "missing_link_no_waiver"
    return Verdict(False, reason, has_closing, has_refs)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--body-file", default=None)
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--author", default=None)
    parser.add_argument("--event-name", default=None)
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)

    body = args.body
    if args.body_file is not None:
        with open(args.body_file, encoding="utf-8") as handle:
            body = handle.read()
    try:
        verdict = evaluate_pr_closes_link(args.title, body, args.label, args.author, args.event_name)
    except TypeError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    message = f"closes-link verdict={verdict.passed} reason={verdict.reason}"
    if verdict.passed:
        print(message)
        return 0
    if args.report_only:
        print(f"::warning::{message} (report-only)")
        return 0
    print(f"::error::{message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
