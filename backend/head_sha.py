"""Shared head-SHA validator for every place the Shepherd checks a head (#5303).

Pure module: no network, no state, no FastAPI. GitHub reports pull-request
heads in lower- or mixed case depending on the endpoint and sometimes as short
OIDs, so a head check must accept hex of the advertised width and hand back one
canonical (trimmed, lowercase) form. Call sites keep their own failure
semantics — an empty string for tolerant ingest, the module's contract error
for validated events — and this module alone decides what counts as a head.
"""

from __future__ import annotations

import re

#: GitHub short OIDs are at least 7 hex characters; sha256 repositories report 64.
HEAD_MIN_CHARS = 7
HEAD_MAX_CHARS = 64
#: A full (sha1) object id, the width the arm contracts require.
FULL_SHA_CHARS = 40

# Use the same widths in review text. Require a token boundary before
# Markdown or prose punctuation, never a prefix of a malformed object ID.
REVIEW_PIN = rf"[0-9a-fA-F]{{{HEAD_MIN_CHARS},{HEAD_MAX_CHARS}}}(?=$|[\s`*'\",;:!?)\]]|\.(?!\w))"
# Only objections bind at loose punctuation. A PASS or withdrawal can clear a hold.
VETO_PIN = rf"[0-9a-fA-F]{{{HEAD_MIN_CHARS},{HEAD_MAX_CHARS}}}(?![0-9a-zA-Z])"
MARKER_VERDICT = rf"FIX-NEEDED|BLOCKED|(?:PASS|WITHDRAWN)(?=(?:\*\*)?\s*@{REVIEW_PIN})"
STAFF_GRANT = rf"(?!\s+#\d+\s+@(?!{REVIEW_PIN}))"

_HEX_ONLY = re.compile(r"[0-9a-fA-F]+\Z")


class HeadShaError(ValueError):
    """The value cannot be a git head object id."""


def _bounds(min_chars: object, max_chars: object) -> tuple[int, int]:
    if isinstance(min_chars, bool) or not isinstance(min_chars, int) or min_chars < 1:
        raise HeadShaError(f"min_chars must be a positive int, got {min_chars!r}")
    if isinstance(max_chars, bool) or not isinstance(max_chars, int) or max_chars < min_chars:
        raise HeadShaError(f"max_chars must be an int >= min_chars, got {max_chars!r}")
    return min_chars, max_chars


def normalize_head_sha(
    value: object,
    *,
    min_chars: int = HEAD_MIN_CHARS,
    max_chars: int = HEAD_MAX_CHARS,
) -> str:
    """Return the canonical lowercase head SHA.

    Pre: ``value`` is a hex string (bools rejected) whose trimmed length is
    within ``[min_chars, max_chars]``; both bounds are positive ints, ordered.
    Post: the result is lowercase hex of an in-range length.
    Raises: :class:`HeadShaError` (a ``ValueError``) on any violation, so a
    wrong type fails with a contract error instead of a bare ``TypeError``.
    """
    low, high = _bounds(min_chars, max_chars)
    if isinstance(value, bool) or not isinstance(value, str):
        raise HeadShaError(f"head sha must be a str, got {type(value).__name__}")
    text = value.strip()
    if not text:
        raise HeadShaError("head sha is empty")
    if not _HEX_ONLY.match(text):
        raise HeadShaError("head sha must be hexadecimal")
    if not low <= len(text) <= high:
        raise HeadShaError(f"head sha length {len(text)} outside [{low}, {high}]")
    return text.lower()


def is_head_sha(value: object, *, min_chars: int = HEAD_MIN_CHARS, max_chars: int = HEAD_MAX_CHARS) -> bool:
    """Total predicate: True exactly when :func:`normalize_head_sha` would accept ``value``."""
    try:
        normalize_head_sha(value, min_chars=min_chars, max_chars=max_chars)
    except HeadShaError:
        return False
    return True


def is_canonical_head_sha(
    value: object,
    *,
    min_chars: int = HEAD_MIN_CHARS,
    max_chars: int = HEAD_MAX_CHARS,
) -> bool:
    """Strict total predicate for whole-value gates that demand the canonical form.

    Pre: both bounds are positive ints, ordered (else :class:`HeadShaError`).
    Post: True exactly when ``value`` is a str equal to its own
    :func:`normalize_head_sha` result — lowercase hex of an in-range length
    with no surrounding whitespace (so ``"abc1234\\n"`` is refused). Never
    raises for a bad ``value``.
    """
    low, high = _bounds(min_chars, max_chars)
    try:
        return normalize_head_sha(value, min_chars=low, max_chars=high) == value
    except HeadShaError:
        return False


def head_sha_or_empty(value: object, *, min_chars: int = HEAD_MIN_CHARS, max_chars: int = HEAD_MAX_CHARS) -> str:
    """Lenient adapter for tolerant ingest paths: the canonical SHA or ``""``."""
    try:
        return normalize_head_sha(value, min_chars=min_chars, max_chars=max_chars)
    except HeadShaError:
        return ""
