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
    "leave this pr unarmed",
    "do not re-arm",
    "do not enqueue",
    "do not auto-merge",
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

#: Bare un-negated hold verbs. In owner and Barb comments a plain ``hold``,
#: ``holding``, ``holds`` or ``held`` anywhere holds unless it is negated in its
#: clause or used as a noun after a determiner, so ordinary owner language in
#: any grammatical person fails closed (#5369, reviews 6510308574 and the
#: third-person probe on 900138d4). Pull-request descriptions keep the named
#: phrases only, so author prose such as "Hold on while the CI run finishes"
#: stays non-holding (#5108).
OWNER_HOLD_BARE_VERBS: tuple[str, ...] = ("hold", "holding", "holds", "held")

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
#: Clause boundaries that isolate a negation from a following hold instruction
#: (a spaced hyphen or en dash counts too: ``Not yet - hold``).
_CLAUSE_SPLIT_RE = re.compile(
    r"[.!?;:\n,]|--+|—|\s[-–]\s|\b(?:so|but|therefore|hence|and)\b",
    re.IGNORECASE,
)
#: Imperative hold phrases whose words may also be hyphenated (``on-hold``)
#: without colliding with label tokens such as ``do-not-merge`` (#5369).
_HYPHENATED_HOLD_PHRASES: frozenset[str] = frozenset({"on hold"})

#: Closed link words allowed between a negator and the hold phrase or verb it
#: governs (``not on hold``, ``Nothing is on hold``, ``not a directive to hold``,
#: ``no need to hold``, ``won't be held``). Any other words between a negator
#: and a hold belong to an earlier clause fragment (``If CI is not green hold
#: this``), so the hold stays active and fails closed (#5369).
_NEGATION_LINK_WORDS = (
    r"(?:(?:is|are|was|were)\s+(?:being\s+)?|(?:be|being|been)\s+)?"
    r"(?:(?:currently|still)\s+)?"
    r"(?:(?:a|an)\s+)?"
    r"(?:(?:directive|instruction|need|reason)\s+)?"
    r"(?:to\s+(?:be\s+)?)?"
    r"(?:on\s+)?"
)
#: Negations that govern an imperative hold phrase or bare hold verb in the same
#: clause (``not a directive to hold this PR``, ``no longer on hold``,
#: ``don't hold this``, ``Nothing is on hold anymore``). Anchored at the end of
#: the clause prefix so an unrelated earlier negation cannot cancel a hold.
_GOVERNING_NEGATION_RE = re.compile(
    r"\b(?:not|never|without|nothing|nobody|no\s+(?:longer|need|reason|directive|instruction)"
    r"|don['’]t|doesn['’]t|didn['’]t|isn['’]t|aren['’]t|wasn['’]t|weren['’]t"
    r"|won['’]t|haven['’]t|hasn['’]t|hadn['’]t|needn['’]t"
    r"|can['’]t|cannot|couldn['’]t|shouldn['’]t|wouldn['’]t)"
    rf"\s+{_NEGATION_LINK_WORDS}$",
    re.IGNORECASE,
)
_BARE_NO_PREFIX_RE = re.compile(r"\bno\s+$", re.IGNORECASE)
# Third-person ``holds no <thing>`` describes absence of a held object, not a
# directive to leave a pull request unarmed (for example, "browser holds no key").
_BARE_HOLDS_NO_OBJECT_RE = re.compile(r"\bholds\s+no\s+\w+", re.IGNORECASE)
#: A bare ``hold``/``holding`` verb; hyphenated tokens (``hold-label``) are not one.
_BARE_HOLD_RE = re.compile(
    rf"(?<![\w-])(?:{'|'.join(re.escape(verb) for verb in OWNER_HOLD_BARE_VERBS)})(?![\w-])",
    re.IGNORECASE,
)
#: A determiner right before ``hold`` makes it a noun (``The hold this PR had``).
_HOLD_NOUN_DETERMINER_RE = re.compile(
    r"\b(?:the|a|an|this|that|its|his|her|their|our|your|my|any|no|every)\s+$",
    re.IGNORECASE,
)
#: A lifted-hold status note (``hold is lifted``, ``Hold was cleared``) is not a hold
#: unless a condition or reversal follows in the same clause.
_HOLD_LIFTED_SUFFIX_RE = re.compile(
    r"^\s+(?:(?:is|was|has\s+been)\s+)?(?:lifted|cleared|removed|released)\b",
    re.IGNORECASE,
)
_HOLD_LIFTED_IN_CLAUSE_RE = re.compile(
    r"\b(?:is|was|has\s+been)\s+(?:lifted|cleared|removed|released)\b",
    re.IGNORECASE,
)
_HOLD_LIFTED_CONDITION_RE = re.compile(
    r"\b(?:only|once|after|until|unless|when|if|by\s+mistake|by\s+accident"
    r"|accidentally|mistakenly|prematurely|not\s+yet)\b",
    re.IGNORECASE,
)
#: A third-person forecast about the PR merging (``This might merge today``) is
#: not a hedged merge decision by the owner.
_MERGE_FORECAST_RE = re.compile(
    r"\b(?:this(?:\s+pr)?|it|the\s+pr)\s+(?:might|may|could)(?:\s+\w+)?\s+merge\b",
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


@lru_cache(maxsize=128)
def _hold_phrase_regex(phrase: str) -> re.Pattern[str]:
    """Word-bounded matcher for one hold phrase that tolerates irregular whitespace.

    Post: each space in ``phrase`` matches a run of spaces/tabs or at most one line
    break (``do  not merge``, ``Do not\\nmerge``); a blank line still separates words.
    ``on hold`` also matches hyphenated ``on-hold`` when not embedded inside a
    longer hyphenated identifier. Release phrases keep the exact :func:`phrase_regex`
    matcher.
    """
    words = [re.escape(word) for word in phrase.split(" ")]
    body = r"(?:[ \t]+|[ \t]*\n[ \t]*)".join(words)
    pattern = rf"(?<!\w)(?:{body})(?!\w)"
    if phrase in _HYPHENATED_HOLD_PHRASES:
        hyphenated = "-".join(words)
        pattern = rf"{pattern}|(?<![\w-]){hyphenated}(?![\w-])"
    return re.compile(pattern, re.IGNORECASE)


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


def _is_negated_in_clause(text: str, start: int, *, allow_bare_no: bool = False) -> bool:
    """True when a negator directly governs the hold phrase or verb at ``start``."""
    clause_prefix = _CLAUSE_SPLIT_RE.split(text[:start])[-1]
    if _GOVERNING_NEGATION_RE.search(clause_prefix):
        return True
    return allow_bare_no and bool(_BARE_NO_PREFIX_RE.search(clause_prefix))


def _is_hold_noun(text: str, start: int, phrase: str) -> bool:
    """True when a ``hold ...`` phrase at ``start`` follows a determiner (a noun, not a verb)."""
    return phrase.casefold().startswith("hold") and bool(_HOLD_NOUN_DETERMINER_RE.search(text[:start]))


def _hold_is_lifted_in_clause(clean: str, end: int, *, allow_clause_body: bool) -> bool:
    """True when the clause after ``hold`` reports an unconditional, un-reversed lift."""
    clause_tail = _CLAUSE_SPLIT_RE.split(clean[end:])[0]
    match = _HOLD_LIFTED_SUFFIX_RE.search(clause_tail)
    if match is None and allow_clause_body:
        match = _HOLD_LIFTED_IN_CLAUSE_RE.search(clause_tail)
    if match is None:
        return False
    return _HOLD_LIFTED_CONDITION_RE.search(clause_tail[match.end() :]) is None


def _bare_comment_holds(clean: str) -> list[tuple[int, str]]:
    """``(offset, verb)`` for every un-negated bare hold verb in ``clean``.

    Pre: ``clean`` is an owner/Barb comment with emphasis stripped.
    Post: the verb holds wherever it sits (``hold``, ``Let's hold``, ``OK, hold``,
    ``I'm holding this PR``, ``LGTM but hold``, ``Owner hold``, ``My hold still
    applies``, ``Put a hold on this``) unless its clause negates it (``Nothing is
    on hold anymore``, ``no hold on this PR``) or states unconditionally that the
    hold is lifted/cleared/removed/released (``hold is lifted``, ``The hold this
    PR had is lifted``). Conditional or reversed lifts fail closed (#5369).
    """
    rows: list[tuple[int, str]] = []
    for match in _BARE_HOLD_RE.finditer(clean):
        start = match.start()
        verb = match.group(0).casefold()
        if _is_negated_in_clause(clean, start, allow_bare_no=verb in {"hold", "holds"}):
            continue
        if verb == "holds" and _BARE_HOLDS_NO_OBJECT_RE.match(clean[start:]):
            continue
        is_det_noun = bool(_HOLD_NOUN_DETERMINER_RE.search(clean[:start]))
        if verb == "hold" and _hold_is_lifted_in_clause(clean, match.end(), allow_clause_body=is_det_noun):
            continue
        rows.append((start, verb))
    return rows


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
    inline emphasis such as ``do **not** merge`` or irregular whitespace such as
    ``do  not merge``). When ``strict_directives`` is true (pull-request
    descriptions), imperative phrases match only in directive position (including
    markdown list, emphasis, and ``@mention`` prefixes) and a bare ``hold`` is not
    a hold (#5108). When ``strict_directives`` is false (owner/Barb comments), any
    un-negated imperative match that is not a noun use (``The hold this PR had``)
    also holds, and so does an un-negated bare hold verb (``hold``, ``holding``,
    ``holds`` or ``held``) wherever it sits, reported as that verb, so owner
    phrasing fails closed (#5369).
    """
    clean, index_map = _strip_markdown_emphasis_with_map(text)
    matches: list[tuple[int, str]] = []
    for phrase in phrases:
        for match in _hold_phrase_regex(phrase).finditer(clean):
            if phrase in OWNER_HOLD_IMPERATIVE_PHRASES and not _directive_position(clean, match.start()):
                if (
                    strict_directives
                    or _is_negated_in_clause(clean, match.start())
                    or _is_hold_noun(clean, match.start(), phrase)
                ):
                    continue
            matches.append((index_map[match.start()], phrase))
    if not strict_directives:
        matches.extend((index_map[start], verb) for start, verb in _bare_comment_holds(clean))
    return sorted(matches, key=lambda row: (row[0], -len(row[1])))


def owner_hold_phrase(text: str) -> str | None:
    """Return the first canonical owner-hold phrase in ``text``, else ``None``."""
    matches = owner_hold_matches(text)
    return matches[0][1] if matches else None


def ambiguous_owner_hold(text: str) -> str | None:
    """Return the hedge word when ``text`` hedges a merge decision, else ``None``.

    Post: a sentence carrying a hedge word and merge-decision vocabulary without a
    plain hold phrase is ambiguous, so callers treat the PR as held (#5369). A
    third-person forecast (``This might merge today``) is not a merge decision.
    """
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        sentence = _MERGE_FORECAST_RE.sub(" ", sentence)
        hedge = _OWNER_HOLD_HEDGE_RE.search(sentence)
        if hedge and _OWNER_HOLD_INTENT_RE.search(sentence):
            return hedge.group(0)
    return None
