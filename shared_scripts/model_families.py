"""Which model families wrote a pull, and which stand behind a review.

A bot login alone does not prove authorship: Gemini (agy) lanes committed as
``d-sorgcodexagent[bot]``. The ``Model:``, ``Agent-Id:`` and ``Co-Authored-By:``
trailers of every commit are read as well. A value naming two things
(``agy/claude-opus-5-6``) counts both families. A review that declares a model
naming no known family is independent of nobody.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from shared_scripts.live_markdown import with_lf_endings

#: Substrings of a bot login or declared model id, and the family each one names.
_FAMILY_TOKENS: tuple[tuple[str, str], ...] = (
    ("openai", "openai"),
    ("codex", "openai"),
    ("gpt", "openai"),
    ("claude", "anthropic"),
    ("fable", "anthropic"),
    ("sonnet", "anthropic"),
    ("opus", "anthropic"),
    ("haiku", "anthropic"),
    ("gemini", "google"),
    ("antigravity", "google"),
    ("agy", "google"),
    ("muse", "meta"),
    ("qwen", "qwen"),
    ("subq", "subq"),
    ("deepseek", "deepseek"),
    ("mimo", "xiaomi"),
    ("kimi", "moonshot"),
    ("grok", "xai"),
    ("cursor", "cursor"),
)

#: OpenAI o-series ids (``o3``, ``openai/o4-mini``) are too short for a substring
#: match: the id must start its word or path segment and hold a single digit.
_O_SERIES = re.compile(r"(?<![a-z0-9._-])o[1-9](?![a-z0-9])")

#: Stands for a declared model no family is known for. It could be anyone's, so
#: it is in every author set and a review carrying it is never independent.
UNMAPPED_FAMILY = "unmapped"

# A trailer or declaration may sit behind a BOM, a list marker of any kind, a task
# box, a heading, bold or a code span. A ``>`` quote is somebody else's text and never
# matches. The lead stays on one line and is possessive, so a long body costs linear time.
_LEAD = r"^(?:[^\S\n]|[\ufeff*_`#+-]|[0-9]{1,9}[.)]|\[[xX \t]?\])*+"
_FLAGS = re.IGNORECASE | re.MULTILINE
# What closes a key: any bold or code markup around it, then the colon.
_KEY_END = r"[*_` \t]*:"
# ``Reviewer model``, ``reviewer_model`` and ``Reviewer-Model`` are the same key.
_REVIEWER_KEY = r"(?:Reviewer[ \t_-]*)?Model"
# A value left blank on its own line is read from the next one with text, as
# ``author_model_from_commit_messages`` does. Git also folds indented lines into it.
# Families are read from that whole block, so no author family is lost. Each
# ``Model:`` is also validated alone: its value ends at the next declaration or list item.
_NEW_ENTRY = rf"(?:{_LEAD}(?:{_REVIEWER_KEY}|Agent-Id|Co-Authored-By){_KEY_END}|[ \t]*(?:[-*+]|[0-9]{{1,9}}[.)])[ \t])"
_VALUE = _KEY_END + r"\s*(\S.*)$"
_FOLDED_VALUE = _KEY_END + r"\s*(\S.*(?:\n[ \t]+\S.*)*)$"
_OWN_VALUE = _KEY_END + rf"\s*(\S.*(?:\n(?!{_NEW_ENTRY})[ \t]+\S.*)*)$"
_COMMIT_MODEL = re.compile(_LEAD + "Model" + _FOLDED_VALUE, _FLAGS)
_EACH_COMMIT_MODEL = re.compile(_LEAD + "Model" + _OWN_VALUE, _FLAGS)
_COMMIT_LANE = re.compile(_LEAD + "Agent-Id" + _FOLDED_VALUE, _FLAGS)
_COMMIT_COAUTHOR = re.compile(_LEAD + "Co-Authored-By" + _FOLDED_VALUE, _FLAGS)
_REVIEW_MODEL = re.compile(_LEAD + _REVIEWER_KEY + _VALUE, _FLAGS)


def _declared(pattern: re.Pattern[str], text: str) -> list[str]:
    """Every value ``pattern`` declares in ``text``, whether its lines end in CRLF, CR or LF."""
    return pattern.findall(with_lf_endings(text))


def _known_families(text: str) -> frozenset[str]:
    """Every model family named in ``text``; empty when none is known."""
    lowered = text.lower()
    named = {family for token, family in _FAMILY_TOKENS if token in lowered}
    if _O_SERIES.search(lowered):
        named.add("openai")
    return frozenset(named)


def families_in(model: str) -> frozenset[str]:
    """Families a declared ``model`` value names.

    Post: ``UNMAPPED_FAMILY`` when a non-blank value names no known family;
    empty only for a blank value, which declares nothing.
    """
    if not model.strip():
        return frozenset()
    return _known_families(model) or frozenset({UNMAPPED_FAMILY})


def commit_messages(rows: Any) -> list[str] | None:
    """Full message of every REST ``/pulls/{pr}/commits`` row.

    Post: None when there are no rows or any message cannot be read, so the
    caller can fail closed instead of missing a trailer.
    """
    if not isinstance(rows, Sequence) or isinstance(rows, str) or not rows:
        return None
    messages: list[str] = []
    for row in rows:
        commit = row.get("commit") if isinstance(row, Mapping) else None
        message = commit.get("message") if isinstance(commit, Mapping) else None
        if not isinstance(message, str):
            return None
        messages.append(message)
    return messages


def commit_identity_families(rows: Iterable[Any]) -> frozenset[str]:
    """Families named by the author and committer identity of REST commit rows."""
    names: list[str] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for node, key in ((row, "login"), (row.get("commit"), "name")):
            for role in ("author", "committer"):
                actor = node.get(role) if isinstance(node, Mapping) else None
                if isinstance(actor, Mapping):
                    names.append(str(actor.get(key) or ""))
    return _known_families("\n".join(names))


def trailer_families(messages: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    """Return (families in commit trailers, ``Model:`` values naming none).

    A co-author or ``Agent-Id:`` naming no family adds nothing: it may be a person
    or a plain lane name.
    """
    families: set[str] = set()
    unmapped: list[str] = []
    for message in messages:
        for value in _declared(_COMMIT_MODEL, message):
            families |= _known_families(value)
        for value in _declared(_EACH_COMMIT_MODEL, message):
            named = _known_families(value)
            families |= named
            if not named:
                unmapped.append(value.strip())
        for value in (*_declared(_COMMIT_LANE, message), *_declared(_COMMIT_COAUTHOR, message)):
            families |= _known_families(value)
            if "@anthropic.com" in value.lower():
                families.add("anthropic")
    return frozenset(families), tuple(unmapped)


#: REST ``/pulls/{pr}/commits`` returns at most this many commits.
MAX_PULL_COMMITS = 250


def author_families_or_refusal(commits: Any, *signals: str) -> tuple[frozenset[str], str]:
    """Return (model families that wrote the pull, "") or (empty, refusal line).

    Pre: ``commits`` are the fully paginated REST ``/pulls/{pr}/commits`` rows;
    ``signals`` are other author names (login, label, author model). Post: an
    unreadable or possibly truncated message list, or a ``Model:`` trailer naming
    no known family, refuses. The set always holds ``UNMAPPED_FAMILY``, so a
    review declaring an unknown model shares a family with every pull.
    """
    messages = commit_messages(commits)
    if messages is None:
        return frozenset(), (
            "REFUSED commit_messages_unreadable: not every commit message could be "
            "read, so the authoring model families are unknown"
        )
    if len(messages) >= MAX_PULL_COMMITS:
        return frozenset(), (
            f"REFUSED commit_messages_truncated: GitHub lists at most "
            f"{MAX_PULL_COMMITS} commits, so some trailers may be missing"
        )
    declared, unmapped = trailer_families(messages)
    if unmapped:
        return frozenset(), (
            f"REFUSED unmapped_author_family: commit trailer Model: {unmapped[0][:60]!r} names no known family"
        )
    named = _known_families("\n".join(signals)) | {UNMAPPED_FAMILY}
    return declared | named | commit_identity_families(commits), ""


def _lane_without_family(message: str) -> bool:
    """True when an ``Agent-Id:`` names no known family and no ``Model:`` says which it is."""
    unknown = any(not _known_families(lane) for lane in _declared(_COMMIT_LANE, message))
    return unknown and not _declared(_COMMIT_MODEL, message)


def every_commit_family(commits: Any) -> frozenset[str]:
    """Families that wrote the pull, or empty unless every commit names one.

    A commit without a trailer counts by its author and committer identity.
    Post: empty for unreadable or possibly truncated rows, for a ``Model:`` value
    naming no known family, for an unknown ``Agent-Id:`` without a ``Model:``, and
    when any single commit yields no family.
    """
    _, refusal = author_families_or_refusal(commits)
    if refusal or any(_lane_without_family(message) for message in commit_messages(commits) or ()):
        return frozenset()
    per_commit = [author_families_or_refusal([row])[0] - {UNMAPPED_FAMILY} for row in commits]
    return frozenset().union(*per_commit) if all(per_commit) else frozenset()


def declared_review_families(marker_model: str, body: str) -> frozenset[str]:
    """Families of ``marker_model`` and every ``Model:`` line of a review body.

    Post: empty when any of those values names no known family.
    """
    named = [_known_families(v) for v in (marker_model, *_declared(_REVIEW_MODEL, body))]
    return frozenset().union(*named) if all(named) else frozenset()


def review_families(login: str, body: str) -> frozenset[str]:
    """Families behind a review: its login's and each declared ``Model:`` line's.

    Post: a declared value naming no known family adds ``UNMAPPED_FAMILY``; the
    login's family never stands in for it.
    """
    declared = (families_in(value) for value in _declared(_REVIEW_MODEL, body))
    return _known_families(login).union(*declared)
