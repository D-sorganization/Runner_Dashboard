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
    "hold the merge",
    "hold merging",
    "pause merge",
    "pause the merge",
    "stop the merge",
    "wait for me",
)

#: Bare un-negated hold verbs. In owner and Barb comments a plain ``hold`` or
#: ``holding`` in directive position holds, so ordinary owner language fails
#: closed (#5369). Pull-request descriptions keep the named phrases only, so
#: author prose such as "Hold on while the CI run finishes" stays non-holding
#: (#5108).
OWNER_HOLD_BARE_VERBS: tuple[str, ...] = ("hold", "holding")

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
#: Paired inline markdown emphasis delimiters (``**bold**``, ``__bold__``,
#: ``*italic*``, ``_italic_``) without touching identifier underscores or list bullets.
_EMPHASIS_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?<!\w)(\*\*|__)(?!\s)([^\n]+?)(?<!\s)\1(?!\w)"),
    re.compile(r"(?<!\w)([*_])(?!\s|\1)([^\n]+?)(?<!\s|\1)\1(?!\w)"),
)
#: Optional markdown lead at the start of a line: blockquotes, headings,
#: unordered/ordered list bullets, task checkboxes, and ``@mentions``.
_LINE_LEAD_PREFIX_RE = re.compile(
    r"[ \t]*(?:>[ \t]*)*(?:(?:[#\-*+]+|\d+[.)])[ \t]+(?:\[[ xX]\][ \t]+)?)*"
    r"(?:@[A-Za-z0-9][A-Za-z0-9_-]*[:,]?[ \t]+)*",
)
#: A phrase at the start of a line, after sentence punctuation, after ``please``,
#: or after a short ``Label:`` prefix is a directive, not a prose mention.
_DIRECTIVE_AFTER_PUNCTUATION_RE = re.compile(
    r"[.!?;:]\s*(?:@[A-Za-z0-9][A-Za-z0-9_-]*[:,]?\s+)*(?:please\s+|kindly\s+)?$",
    re.IGNORECASE,
)
_DIRECTIVE_AFTER_POLITE_RE = re.compile(r"(?:^|[\s*_>#-])(?:please|kindly)\s+$", re.IGNORECASE)
_DIRECTIVE_LABEL_PREFIX_RE = re.compile(r"[ \t]*[*_#>\-]*[A-Za-z][A-Za-z \-]{0,30}[ \t]*:[ \t]*\**[ \t]*")
#: Clause boundaries that isolate a negation from a following hold instruction.
_CLAUSE_SPLIT_RE = re.compile(r"[.!?;:\n,]|--+|—|\b(?:so|but|therefore|hence)\b", re.IGNORECASE)
#: Negations that invert an imperative hold phrase in the same clause
#: (``not a directive to hold this PR``, ``no longer on hold``, ``don't hold this``).
_IMPERATIVE_NEGATION_RE = re.compile(
    r"\b(?:not|never|without|no\s+(?:longer|need|reason)"
    r"|don['’]t|doesn['’]t|didn['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t|won['’]t|needn['’]t"
    r"|(?:can['’]t|cannot|couldn['’]t|shouldn['’]t|wouldn['’]t)(?!\s+(?:we|you|i)\b))\b",
    re.IGNORECASE,
)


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


def _strip_markdown_emphasis_with_map(text: str) -> tuple[str, list[int]]:
    """Strip paired inline emphasis markers while tracking original character offsets.

    Pre: ``text`` is markdown; identifier underscores (``a_b``) and list bullets
    (``* item``) are not paired emphasis.
    Post: returns ``(clean, index_map)`` where ``len(clean) == len(index_map)`` and
    ``index_map[i]`` is the original offset of ``clean[i]`` in ``text``.
    """
    chars = list(text)
    indices = list(range(len(text)))
    for pattern in _EMPHASIS_PATTERNS:
        while True:
            joined = "".join(chars)
            matches = list(pattern.finditer(joined))
            if not matches:
                break
            drop: set[int] = set()
            for match in matches:
                delim_len = len(match.group(1))
                drop.update(range(match.start(), match.start() + delim_len))
                drop.update(range(match.end() - delim_len, match.end()))
            chars = [ch for idx, ch in enumerate(chars) if idx not in drop]
            indices = [orig for idx, orig in enumerate(indices) if idx not in drop]
    return "".join(chars), indices


def _directive_position(text: str, start: int) -> bool:
    """True when the phrase at ``start`` sits in an imperative position."""
    prefix = text[:start]
    line_prefix = prefix.rsplit("\n", 1)[-1]
    lead = _LINE_LEAD_PREFIX_RE.match(line_prefix)
    remainder = line_prefix[lead.end() :] if lead else line_prefix
    if not remainder.strip():
        return True
    if _DIRECTIVE_AFTER_PUNCTUATION_RE.search(prefix) or _DIRECTIVE_AFTER_POLITE_RE.search(remainder):
        return True
    return bool(_DIRECTIVE_LABEL_PREFIX_RE.fullmatch(remainder))


def _is_negated_in_clause(text: str, start: int) -> bool:
    """True when ``text`` negates the imperative hold phrase at ``start`` in the same clause."""
    clause_prefix = _CLAUSE_SPLIT_RE.split(text[:start])[-1]
    return bool(_IMPERATIVE_NEGATION_RE.search(clause_prefix))


def owner_hold_matches(
    text: str,
    phrases: Sequence[str] = OWNER_HOLD_PHRASES,
    *,
    strict_directives: bool = True,
) -> list[tuple[int, str]]:
    """Return ``(start, phrase)`` for every owner-hold phrase in ``text``.

    Pre: ``text`` is the owner's own words; callers pass
    :func:`strip_markdown_code` first when the text is a pull-request body.
    Post: earliest match first, longest phrase at the same offset (with offsets
    mapped back to ``text``); declarative phrases match anywhere (even across
    inline emphasis such as ``do **not** merge``). When ``strict_directives`` is
    true (pull-request descriptions), imperative phrases match only in directive
    position (including markdown list, emphasis, and ``@mention`` prefixes). When
    ``strict_directives`` is false (owner/Barb comments), any un-negated
    imperative match also holds so owner phrasing fails closed (#5369), and a
    bare un-negated ``hold``/``holding`` in directive position is a hold too.
    """
    clean, index_map = _strip_markdown_emphasis_with_map(text)
    matches: list[tuple[int, str]] = []
    for phrase in phrases:
        for match in phrase_regex((phrase,)).finditer(clean):
            if phrase in OWNER_HOLD_IMPERATIVE_PHRASES and not _directive_position(clean, match.start()):
                if strict_directives or _is_negated_in_clause(clean, match.start()):
                    continue
            matches.append((index_map[match.start()], phrase))
    if not strict_directives:
        for verb in OWNER_HOLD_BARE_VERBS:
            for match in phrase_regex((verb,)).finditer(clean):
                if not _directive_position(clean, match.start()):
                    continue
                if _is_negated_in_clause(clean, match.start()):
                    continue
                matches.append((index_map[match.start()], verb))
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
