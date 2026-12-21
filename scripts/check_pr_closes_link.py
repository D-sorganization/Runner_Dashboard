#!/usr/bin/env python3
"""Report-only Closes-link check for feat:/fix: PRs (Runner_Dashboard#5179).

Contract: title/body/labels/author/event in, verdict out. Non-string or
bool inputs are rejected with TypeError. merge_group is a no-op pass.
Only text that asserts a link counts: fenced blocks, HTML comments and inline
code spans are masked out first, so quoting the PR template does not pass.

Verdict semantics (#5203). Each situation maps to exactly one Outcome; an
unmapped situation is an ERROR, never a default:

- PASS    — the closes-link rule is satisfied outright.
- WARNING — advisory outcome: a report-only violation, or a closes-waiver.
            A waiver is honoured (exit 0) but reported as a warning, never as
            a silent pass.
- SKIPPED — prerequisite absent. Emitted by the workflow, not by this script;
            the token lives here so both sides pin one vocabulary.
- ERROR   — tool/contract failure (exit 2). Never blurred with a warning.

Rollout is report-only and advisory by design: the workflow passes
--report-only, and because `pull_request` runs the workflow file from the PR's
own revision, this check must never be promoted to a required status check.

Log lines carry a stable identifier and a summary (pr=, outcome=, reason=) —
never PR title/body/author text. Exit codes: 0 advisory/pass, 1 policy
violation in enforced mode, 2 tool error.
"""

from __future__ import annotations

import argparse
import enum
import json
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
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
_FENCE_MARKER_RE = re.compile(r"^ {0,3}(?P<marker>`{3,}|~{3,})")


@dataclass(frozen=True)
class Verdict:
    """Outcome of the Closes-link evaluation."""

    passed: bool
    reason: str
    has_closing_link: bool = False
    has_refs_link: bool = False


class Outcome(enum.Enum):
    """The three reportable verdicts plus pass (#5203); values are the wire tokens."""

    PASS = "pass"
    WARNING = "warning"
    SKIPPED = "skipped"
    ERROR = "error"


class UnknownVerdictReason(ValueError):
    """Raised when a reason token has no Outcome: an error, never a default."""


# Total map: every reason `evaluate_pr_closes_link` can emit appears exactly once.
OUTCOME_BY_REASON: dict[str, Outcome] = {
    "merge_group": Outcome.PASS,
    "bot": Outcome.PASS,
    "exempt_prefix": Outcome.PASS,
    "not_gated": Outcome.PASS,
    "closing_link": Outcome.PASS,
    "closes_waiver": Outcome.WARNING,
    "refs_only_no_waiver": Outcome.WARNING,
    "missing_link_no_waiver": Outcome.WARNING,
}


def outcome_for_reason(reason: str) -> Outcome:
    """Map one verdict reason to exactly one Outcome; unmapped is an error."""
    try:
        return OUTCOME_BY_REASON[reason]
    except KeyError as exc:
        raise UnknownVerdictReason(f"unmapped closes-link reason: {reason!r}") from exc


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


def _fence_marker(line: str) -> str | None:
    """Return the fence marker of an opening/closing fenced-block line."""
    match = _FENCE_MARKER_RE.match(line)
    return match.group("marker") if match else None


def _strip_fenced_blocks(text: str) -> str:
    """Blank out ``` / ~~~ fenced blocks, keeping the line structure.

    An unterminated fence hides the rest of the body on purpose: a snippet the
    author forgot to close is still a snippet, not a linkage claim.
    """
    kept: list[str] = []
    open_marker: str | None = None
    for line in text.split("\n"):
        marker = _fence_marker(line)
        if open_marker is not None:
            if marker is not None and marker[0] == open_marker[0] and len(marker) >= len(open_marker):
                open_marker = None
            kept.append("")
            continue
        if marker is not None:
            open_marker = marker
            kept.append("")
            continue
        kept.append(line)
    return "\n".join(kept)


def _mask_forged_records(body: str) -> str:
    """Remove text that documents a link instead of asserting one.

    Order matters: fences are stripped first so an unclosed ``<!--`` inside a
    code sample cannot swallow the real body text that follows it.
    """
    without_fences = _strip_fenced_blocks(body)
    without_comments = _HTML_COMMENT_RE.sub(" ", without_fences)
    return _INLINE_CODE_RE.sub(" ", without_comments)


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

    normalized = _mask_forged_records(body.replace("\r\n", "\n").replace("\r", "\n"))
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


def _error(ident: str, kind: str) -> int:
    """One payload-free error line; a tool error is an error, never a warning."""
    print(f"::error::closes-link {ident} outcome={Outcome.ERROR.value} kind={kind}", file=sys.stderr)
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--title", default="")
    parser.add_argument("--body", default="")
    parser.add_argument("--body-file", default=None)
    parser.add_argument("--label", action="append", default=[])
    parser.add_argument("--labels-json", default=None, help="JSON list of label names (workflow env input)")
    parser.add_argument("--author", default=None)
    parser.add_argument("--event-name", default=None)
    parser.add_argument(
        "--event-path",
        default=None,
        help="GitHub event payload JSON file (event-bound workflow input; exclusive with metadata flags)",
    )
    parser.add_argument("--pr-number", type=int, default=None, help="stable identifier for log lines")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)

    ident = f"pr={args.pr_number}" if args.pr_number is not None else "pr=unknown"
    title = args.title
    body = args.body
    labels = list(args.label)
    author = args.author
    if args.event_path is not None:
        # The event payload is the workflow's input path: it keeps contributor
        # text out of the step-level `env:` block that Actions echoes into the
        # run log. Mixing sources would make the checked values ambiguous.
        if (
            args.title
            or args.body
            or args.body_file is not None
            or args.label
            or args.labels_json is not None
            or args.author is not None
        ):
            return _error(ident, "event_path_conflicts_with_flags")
        try:
            with open(args.event_path, encoding="utf-8") as handle:
                event = json.load(handle)
            payload = event["pull_request"]
            title = payload.get("title") or ""
            body = payload.get("body") or ""
            labels = [label["name"] for label in payload.get("labels") or []]
            author = (payload.get("user") or {}).get("login")
        except (OSError, json.JSONDecodeError, KeyError, TypeError, AttributeError):
            return _error(ident, "event_payload_invalid")
    else:
        if args.body_file is not None:
            with open(args.body_file, encoding="utf-8") as handle:
                body = handle.read()
        if args.labels_json is not None:
            try:
                parsed = json.loads(args.labels_json)
            except json.JSONDecodeError:
                return _error(ident, "labels_json_invalid")
            if not isinstance(parsed, list):
                return _error(ident, "labels_json_shape")
            labels.extend(parsed)
    try:
        verdict = evaluate_pr_closes_link(title, body, labels, author, args.event_name)
    except TypeError as exc:
        return _error(ident, f"contract:{exc}")
    try:
        outcome = outcome_for_reason(verdict.reason)
    except UnknownVerdictReason:
        return _error(ident, "unmapped_reason")
    message = f"closes-link {ident} outcome={outcome.value} reason={verdict.reason}"
    if outcome is Outcome.PASS:
        print(message)
        return 0
    if args.report_only:
        print(f"::warning::{message} (report-only advisory, not a merge gate)")
        return 0
    if verdict.passed:  # waiver honoured: the gate passes, the report still says warning
        print(f"::notice::{message} (waiver honoured)")
        return 0
    print(f"::error::{message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
