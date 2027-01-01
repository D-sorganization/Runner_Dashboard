"""Which model families wrote a pull, and which stand behind a review.

A bot login alone does not prove authorship: Gemini (agy) lanes committed as
``d-sorgcodexagent[bot]``. The ``Model:``, ``Agent-Id:`` and ``Co-Authored-By:``
trailers of every commit are read as well. A value naming two things
(``agy/claude-opus-5-6``) counts both families. Only the identifier that opens a
declared value can make it known; text after it never does. A review that declares a model
naming no known family is independent of nobody.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import dropwhile, takewhile
from typing import Any

from shared_scripts.field_lines import FieldReader, plain
from shared_scripts.live_markdown import is_quoted, with_lf_endings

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
    ("composer", "cursor"),
    ("glm", "zhipu"),
    ("zhipu", "zhipu"),
)

#: OpenAI o-series ids (``o3``, ``openai/o4-mini``) are too short for a substring
#: match: the id must start its word or path segment and hold a single digit.
_O_SERIES = re.compile(r"(?<![a-z0-9._-])o[1-9](?![a-z0-9])")

#: Makers whose name may stand before their model (``google/gemini-4``, ``Google Gemini 4``).
#: A maker alone names no model.
_MAKERS: dict[str, str] = {
    "alibaba": "qwen",
    "anthropic": "anthropic",
    "anthropic-api": "anthropic",
    "google": "google",
    "meta": "meta",
    "moonshot": "moonshot",
    "moonshotai": "moonshot",
    "openai": "openai",
    "x-ai": "xai",
    "xai": "xai",
    "xiaomi": "xiaomi",
    "z-ai": "zhipu",
    "zhipu": "zhipu",
}
#: Services that run other makers' models, so their name in a path says nothing about the model.
_HOSTS = frozenset({"alibaba-cloud", "nvidia", "nvidia-nim", "ollama", "ollama-cloud", "ollama-local", "openrouter"})

#: One part of an identifier: ``qwen3-coder:480b``. A colon before a space ends it.
_PART = r"[^\W_](?:[\w.+@-]|:(?=\w))*+"
#: The identifier that opens a value, after at most one opening quote or bracket. A spaced
#: slash joins two parts unless what follows it is another field (``/ Lane: x``).
_IDENTIFIER = re.compile(rf"\s*[\"'(\[<\u201c\u2018]?_*+(?P<path>{_PART}(?:[ \t]*+/[ \t]*+{_PART}(?![ \t]*+[:=]))*+)")
_NEXT_WORD = re.compile(rf"[ \t]++(?P<word>{_PART})")
#: A part names a family only when it starts with the family's word: ``mystery-codex`` does not.
_FAMILY_START = re.compile(
    rf"(?:(?:chat)?(?:{'|'.join(token for token, _ in _FAMILY_TOKENS)})(?![^\W\d_])|o[1-9](?![a-z0-9]))"
)

#: Stands for a declared model no family is known for. It could be anyone's, so
#: it is in every author set and a review carrying it is never independent.
UNMAPPED_FAMILY = "unmapped"

_FIELDS = FieldReader(
    {
        "reviewer_model": ("reviewer s? model", "reviewer model (?:id|name|used)"),
        "model": ("model",),
        "lane": ("agent id",),
        "coauthor": ("co authored by",),
    },
    loose=frozenset({"reviewer_model"}),
)
_REVIEW_MODEL_KEYS = frozenset({"model", "reviewer_model"})
#: Characters some readers end a line at and Git and Markdown do not. What follows one is
#: read as a folded line: it may open a declaration, and otherwise still counts in the value.
_OTHER_LINE_BREAK = re.compile(r"[\v\f\x1c-\x1e\x85\u2028\u2029]")
_LIST_ITEM = re.compile(r"\s*(?:[-+\u2022\u2023\u25e6\u2013]|[0-9]{1,9}[.)])\s+")
_LINK_TARGET = re.compile(r"\]\([^()\s]*\)")
#: An identifier cut by a line break, such as ``ollama/``.
_CUT_IDENTIFIER = re.compile(r"\S*\w[/-]")


@dataclass(frozen=True)
class _Declaration:
    """One declared value. ``name`` alone must name a family; ``rest`` is folded text that may add one.

    ``name`` is empty when the value is blank or cannot be read as a name.
    """

    key: str
    name: str
    rest: str = ""


def _lines(text: str) -> list[str]:
    """The lines of ``text``, whatever its line endings, with text after another break folded."""
    return _OTHER_LINE_BREAK.sub("\n ", with_lf_endings(text)).split("\n")


def _is_folded(line: str) -> bool:
    return line[:1] in {" ", "\t"} and bool(line.strip())


def _shown_name(value: str) -> str:
    """``value`` without link targets and closed HTML comments, which a reader does not see."""
    shown, opened, rest = value.partition("<!--")
    while opened:
        hidden, closed, after = rest.partition("-->")
        if not closed:
            shown += rest
            break
        before, opened, rest = after.partition("<!--")
        shown += " " + before
    return _LINK_TARGET.sub("]", shown).strip()


def _read_value(key: str, value: str, following: Sequence[str]) -> _Declaration:
    """The declaration of ``value``, continued on ``following`` up to the next declaration.

    A value left blank is read from the next line with text when that is one word, and an
    identifier cut at ``/`` or ``-`` takes one folded word. Prose on a later line never
    vouches for a name.
    """
    after = list(following)
    if not value.strip():
        after = list(dropwhile(lambda line: not line.strip(), after))
        if not after or is_quoted(after[0]):
            return _Declaration(key, "")
        value = _LIST_ITEM.sub("", plain(after.pop(0)), count=1)
        if len(value.split()) != 1:
            return _Declaration(key, "", value)
    name = _shown_name(value)
    folded = [plain(line) for line in takewhile(_is_folded, after)]
    if name.endswith(("/", "-")):
        words = folded[0].split() if folded else []
        joined = _CUT_IDENTIFIER.fullmatch(name) and len(words) == 1
        name = name + words[0] if joined else ""
    return _Declaration(key, name, "\n".join([value, *(line for line in folded if not _LIST_ITEM.match(line))]))


def _declarations(text: str) -> list[_Declaration]:
    """Every declaration in ``text``, in order, whatever its line endings.

    Post: each value ends at the next declaration, so none hides or vouches for another. A
    value that cannot be read is kept with an empty name, so the caller can refuse it.
    """
    lines = _lines(text)
    opened = [(at, fields) for at, line in enumerate(lines) if (fields := _FIELDS.read(line))]
    ends = [*(at for at, _ in opened), len(lines)][1:]
    return [
        _read_value(field.key, field.value, lines[at + 1 : end] if field.last else ())
        for (at, fields), end in zip(opened, ends, strict=True)
        for field in fields
    ]


def _author_text(message: str) -> str:
    """The text of every author trailer, with the whole folded block under it.

    Post: no author family is lost to a value that ends early. A reviewer key adds nothing
    unless it is folded into an author trailer.
    """
    kept: list[str] = []
    in_block = waiting = False
    for line in _lines(message):
        if in_block and (_is_folded(line) or (waiting and line.strip())):
            kept.append(plain(line))
            waiting = False
            continue
        author = [field for field in _FIELDS.read(line) if field.key != "reviewer_model"]
        if author:
            kept += [field.value for field in author]
            in_block, waiting = True, not author[-1].value.strip()
        elif line.strip() or not waiting:
            in_block = waiting = False
    return "\n".join(kept)


def _review_families(body: str) -> list[frozenset[str]]:
    """Families of each model a review ``body`` declares; empty for one that names none."""
    return [
        _declared_families(found.name, found.rest) for found in _declarations(body) if found.key in _REVIEW_MODEL_KEYS
    ]


def is_model_field(line: str) -> bool:
    """True when ``line`` holds a ``Model:`` or ``Reviewer model:`` field in any form."""
    return any(field.key in _REVIEW_MODEL_KEYS for field in _FIELDS.read(line))


def known_families(text: str) -> frozenset[str]:
    """Every model family named in ``text``; empty when none is known."""
    lowered = text.lower()
    named = {family for token, family in _FAMILY_TOKENS if token in lowered}
    if _O_SERIES.search(lowered):
        named.add("openai")
    return frozenset(named)


def _opens_with_known_model(value: str) -> bool:
    """True when the identifier that starts ``value`` is a model of a known family (#5615).

    Post: text after the identifier never makes this True, whatever separates it. Every part
    of a path must be a known family, or a maker or host before the last part. A maker
    written as a separate word counts only before a model of its own family.
    """
    found = _IDENTIFIER.match(plain(value).lower())
    if found is None:
        return False
    *route, model = (part.strip() for part in found["path"].split("/"))
    if any(part not in _HOSTS and part not in _MAKERS and not _FAMILY_START.match(part) for part in route):
        return False
    if model in _MAKERS and (following := _NEXT_WORD.match(found.string, found.end())):
        model = following["word"]
        if _MAKERS[found["path"].rsplit("/", 1)[-1].strip()] not in known_families(model):
            return False
    return bool(_FAMILY_START.match(model))


def _declared_families(name: str, rest: str = "") -> frozenset[str]:
    """Families of the model ``name`` declares, or empty when its identifier is not a known model.

    Post: once the identifier is known, other families named beside it are added. They can
    only make a review less independent.
    """
    return known_families(f"{name}\n{rest}") if _opens_with_known_model(name) else frozenset()


def families_in(model: str) -> frozenset[str]:
    """Families a declared ``model`` value names.

    Post: ``UNMAPPED_FAMILY`` when a non-blank value does not open with a known model;
    empty only for a blank value, which declares nothing.
    """
    if not model.strip():
        return frozenset()
    return _declared_families(model) or frozenset({UNMAPPED_FAMILY})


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
    return known_families("\n".join(names))


def trailer_families(messages: Iterable[str]) -> tuple[frozenset[str], tuple[str, ...]]:
    """Return (families in commit trailers, ``Model:`` values naming none).

    A co-author or ``Agent-Id:`` naming no family adds nothing: it may be a person
    or a plain lane name. A ``Model:`` that is blank or unreadable names no family.
    """
    families: set[str] = set()
    unmapped: list[str] = []
    for message in messages:
        text = _author_text(message)
        families |= known_families(text)
        if "@anthropic.com" in text.lower():
            families.add("anthropic")
        for found in _declarations(message):
            if found.key == "model" and not _opens_with_known_model(found.name):
                unmapped.append(found.name or found.rest.strip())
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
    named = known_families("\n".join(signals)) | {UNMAPPED_FAMILY}
    return declared | named | commit_identity_families(commits), ""


def _lane_id(value: str) -> str:
    """The lane id that opens ``value``, without any text after it."""
    found = _IDENTIFIER.match(value)
    return found["path"].split("/")[0] if found else ""


def _lane_without_family(message: str) -> bool:
    """True when any one ``Agent-Id:`` names no known family and no ``Model:`` says which it is.

    A lane id is not a model, so its family may stand anywhere in it (``lm-codex-desk``).
    """
    found = _declarations(message)
    unknown = any(item.key == "lane" and not known_families(_lane_id(item.name)) for item in found)
    return unknown and all(item.key != "model" for item in found)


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
    named = [_declared_families(marker_model), *_review_families(body)]
    return frozenset().union(*named) if all(named) else frozenset()


def review_families(login: str, body: str) -> frozenset[str]:
    """Families behind a review: its login's and each declared ``Model:`` line's.

    Post: a declared value that is blank or names no known family adds
    ``UNMAPPED_FAMILY``; the login's family never stands in for it.
    """
    declared = (families or {UNMAPPED_FAMILY} for families in _review_families(body))
    return known_families(login).union(*declared)
