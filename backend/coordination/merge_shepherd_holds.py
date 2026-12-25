"""Canonical merge-shepherd hold labels (#4573) and owner-hold phrases (#5369).

Pre: callers compare GitHub issue/PR labels case-insensitively.
Post: every merge-shepherd code path uses ``MERGE_SHEPHERD_HOLD_LABELS`` (or a documented subset)
from this module, not a locally defined hold set; every owner-hold phrase check reads
``OWNER_HOLD_PHRASES`` through :func:`owner_hold_matches`, so the auto-arm and requeue gates
cannot drift apart, and every pull-request body is read through :func:`strip_markdown_code`
so prose quoting the vocabulary in code spans is not a hold. The list is documented in
``docs/development/merge-shepherd-hold-vocabulary.md``.
"""

from __future__ import annotations

import enum
import re
from collections.abc import Sequence
from functools import lru_cache


class _StrEnum(str, enum.Enum):  # noqa: UP042
    """Python 3.10 compatible StrEnum helper."""

    pass


class MergeShepherdHoldLabel(_StrEnum):
    """Typed GitHub labels that block merge-shepherd arming."""

    BLOCKED = "blocked"
    DO_NOT_AUTOMATE = "do-not-automate"
    DO_NOT_MERGE = "do-not-merge"
    DNM = "dnm"
    DRAIN_HOLD = "drain-hold"
    HOLD = "hold"
    MERGE_HOLD = "merge:hold"
    NEEDS_DECISION = "needs-decision"
    NEEDS_DIETER = "needs-dieter"
    NEEDS_OWNER = "needs-owner"
    WIP = "wip"


MERGE_SHEPHERD_HOLD_LABELS: frozenset[str] = frozenset(member.value for member in MergeShepherdHoldLabel)

LOW_RISK_SHEPHERD_BLOCKED_LABELS: frozenset[str] = frozenset(
    {
        MergeShepherdHoldLabel.HOLD.value,
        MergeShepherdHoldLabel.DO_NOT_MERGE.value,
        MergeShepherdHoldLabel.NEEDS_DIETER.value,
    }
)

MERGE_SHEPHERD_HOLD_TITLE_RE = re.compile(
    r"\[hold\]|\(held\)|\(hold\)|^\s*hold\b",
    re.IGNORECASE,
)


def normalize_hold_label(label: str) -> str:
    return str(label).strip().casefold()


def label_is_merge_shepherd_hold(label: str) -> bool:
    return normalize_hold_label(label) in MERGE_SHEPHERD_HOLD_LABELS


def pr_title_indicates_hold(title: str) -> bool:
    return bool(title and MERGE_SHEPHERD_HOLD_TITLE_RE.search(title))


#: Owner-hold phrases that state the merge decision outright (#5369). They hold
#: anywhere in prose: no sentence quoting one of them reads as approval.
OWNER_HOLD_DECLARATIVE_PHRASES: tuple[str, ...] = (
    "do not merge",
    "don't merge",
    "don’t merge",
    "not ready to merge",
    "leave unarmed",
    "stay unarmed",
    "keep unarmed",
    "remain unarmed",
    "deliberately unarmed",
    "intentionally unarmed",
)

#: Imperative owner-hold phrases (#5369). They only hold in directive position,
#: so prose that quotes the vocabulary ("not a directive to hold this PR") is
#: not a hold (#5108).
OWNER_HOLD_IMPERATIVE_PHRASES: tuple[str, ...] = (
    "hold this",
    "hold it",
    "hold off",
    "hold, please",
    "hold please",
    "on hold",
    "pause merge",
    "pause the merge",
    "wait for me",
)

OWNER_HOLD_PHRASES: tuple[str, ...] = OWNER_HOLD_DECLARATIVE_PHRASES + OWNER_HOLD_IMPERATIVE_PHRASES

#: Release vocabulary: the only phrasings that lift a hold. ``retry`` and
#: ``requeue`` are one authorization family; the owner unblock is its own stamp.
OWNER_HOLD_RETRY_PHRASES: tuple[str, ...] = ("retry authorized", "requeue authorized")
OWNER_HOLD_UNBLOCK_PHRASES: tuple[str, ...] = ("owner unblock approved",)
OWNER_HOLD_RELEASE_PHRASES: tuple[str, ...] = OWNER_HOLD_RETRY_PHRASES + OWNER_HOLD_UNBLOCK_PHRASES

#: Hedge words that make a merge decision unclear, so the gate fails closed.
_OWNER_HOLD_HEDGE_RE = re.compile(
    r"\b(?:maybe|perhaps|possibly|might|not sure|unsure|undecided|tbd|hmm+|thinking about|considering)\b",
    re.IGNORECASE,
)
#: Merge-decision vocabulary a hedge must be about. "merge throughput" is not one.
_OWNER_HOLD_INTENT_RE = re.compile(
    r"\b(?:hold|holding|held|pause|pausing|arm|arming|requeue|requeuing"
    r"|(?:should|shall|can|could|will|would|to|not|won't|never)(?:\s+\w+){0,2}\s+merge"
    r"|merge\s+(?:now|yet|at all|today|until|before|after))\b",
    re.IGNORECASE,
)
_SENTENCE_SPLIT_RE = re.compile(r"[.!?;\n]")
_FENCED_CODE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")
#: A phrase at the start of a line, after sentence punctuation, after ``please``,
#: or after a short ``Label:`` prefix is a directive, not a prose mention.
_DIRECTIVE_AFTER_PUNCTUATION_RE = re.compile(r"[.!?;:]\s*(?:please\s+|kindly\s+)?$", re.IGNORECASE)
_DIRECTIVE_AFTER_POLITE_RE = re.compile(r"(?:^|[\s*_>#-])(?:please|kindly)\s+$", re.IGNORECASE)
_DIRECTIVE_LABEL_PREFIX_RE = re.compile(r"[ \t]*[*_#>\-]*[A-Za-z][A-Za-z \-]{0,30}[ \t]*:[ \t]*\**[ \t]*")


@lru_cache(maxsize=64)
def _phrase_regex(phrases: tuple[str, ...]) -> re.Pattern[str]:
    """One word-bounded alternation over ``phrases``, case-insensitive."""
    alternation = "|".join(re.escape(phrase) for phrase in phrases)
    return re.compile(rf"(?<!\w)(?:{alternation})(?!\w)", re.IGNORECASE)


def phrase_regex(phrases: Sequence[str]) -> re.Pattern[str]:
    """Return the word-bounded matcher for ``phrases`` (cached per tuple)."""
    return _phrase_regex(tuple(phrases))


def strip_markdown_code(text: str) -> str:
    """Remove fenced code blocks and paired inline code spans; leave unclosed spans intact.

    Pre: ``text`` is markdown that may quote the vocabulary in code.
    Post: the returned text keeps every non-code character, so a phrase quoted in a
    code span no longer reads as a directive. Unpaired backticks are kept, so a
    malformed span fails closed instead of hiding a hold.
    """
    without_fences = _FENCED_CODE_RE.sub(" ", text)
    return _INLINE_CODE_RE.sub(" ", without_fences)


def _directive_position(text: str, start: int) -> bool:
    """True when the phrase at ``start`` sits in an imperative position."""
    prefix = text[:start]
    line_prefix = prefix.rsplit("\n", 1)[-1]
    if not line_prefix.strip():
        return True
    if _DIRECTIVE_AFTER_PUNCTUATION_RE.search(prefix) or _DIRECTIVE_AFTER_POLITE_RE.search(prefix):
        return True
    return bool(_DIRECTIVE_LABEL_PREFIX_RE.fullmatch(line_prefix))


def owner_hold_matches(
    text: str,
    phrases: Sequence[str] = OWNER_HOLD_PHRASES,
) -> list[tuple[int, str]]:
    """Return ``(start, phrase)`` for every owner-hold phrase in ``text``.

    Pre: ``text`` is the owner's own words; callers pass
    :func:`strip_markdown_code` first when the text is a pull-request body.
    Post: earliest match first, longest phrase at the same offset; declarative
    phrases match anywhere and imperative phrases only in directive position.
    """
    lowered = text.casefold()
    matches: list[tuple[int, str]] = []
    for phrase in phrases:
        for match in phrase_regex((phrase,)).finditer(lowered):
            if phrase in OWNER_HOLD_IMPERATIVE_PHRASES and not _directive_position(lowered, match.start()):
                continue
            matches.append((match.start(), phrase))
    return sorted(matches, key=lambda row: (row[0], -len(row[1])))


def owner_hold_phrase(text: str) -> str | None:
    """Return the first canonical owner-hold phrase in ``text``, else ``None``."""
    matches = owner_hold_matches(text)
    return matches[0][1] if matches else None


def ambiguous_owner_hold(text: str) -> str | None:
    """Return the hedge word when ``text`` hedges a merge decision, else ``None``.

    Post: a sentence carrying a hedge word and merge-decision vocabulary without a
    plain hold phrase is ambiguous, so callers treat the PR as held (#5369).
    """
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        hedge = _OWNER_HOLD_HEDGE_RE.search(sentence)
        if hedge and _OWNER_HOLD_INTENT_RE.search(sentence):
            return hedge.group(0)
    return None
