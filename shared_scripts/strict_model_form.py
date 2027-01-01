"""The one form in which a shared-login PASS may name models (#5615).

Commits carry unindented ``Model: <id>`` trailers, one per line, and the review carries one
``Reviewer model: <id>`` line. Ids are the configured ones, bare or as ``provider/model``.
Any other model-looking field refuses that PASS, so no other spelling has to be parsed.

This decides only whether a shared-login PASS counts. Objections, holds and author families
are read by ``field_lines`` and ``model_families``, which accept every form.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from shared_scripts.field_lines import plain
from shared_scripts.live_markdown import with_lf_endings
from shared_scripts.model_families import is_model_field

_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "staff_model_tiers.json"

_COMMIT_KEY = "Model"
_REVIEW_KEY = "Reviewer model"

#: ``model`` and a colon with nothing but marks, brackets or a qualifier between, anywhere in a line.
_MODEL_COLON = re.compile(
    r"(?<![^\W_])models?(?:[\W_]*(?:ids?|names?|used|version))*+(?:\([^():]*\)|[^\w:]|_)*+:", re.IGNORECASE
)
#: ``fix(models):`` opens a commit subject and names no model.
_COMMIT_SCOPE = re.compile(
    r"\A[ \t*-]*+(?:build|chore|ci|docs|feat|fix|perf|refactor|revert|style|test)\([^()]*\)!?:", re.IGNORECASE
)
_FIELD_SEPARATOR = re.compile(r"[|;,\u00b7\u2022]")
_KEY_END = re.compile(r"[:=\u2013\u2014]|(?<=\s)-(?=\s)")
_BRACKETED = re.compile(r"\([^()]*\)")
_WORD = re.compile(r"[^\W\d_]+")
#: A key longer than this is a sentence that mentions a model.
_MAX_KEY_WORDS = 6
#: Last words of a key that stands alone on its line or in a table cell.
_LONE_KEY_ENDS = frozenset({"model", "models", "id", "name", "used"})


def configured_model_ids() -> frozenset[str]:
    """Every id in the staff tier table, bare and as ``provider/model``.

    Post: empty when the table cannot be read, so that no id is accepted.
    """
    try:
        data = json.loads(_CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset()
    tiers = data.get("models_by_tier") if isinstance(data, Mapping) else None
    tables = tiers.values() if isinstance(tiers, Mapping) else ()
    return frozenset(
        model_id
        for table in tables
        if isinstance(table, Mapping)
        for provider, model in table.items()
        if isinstance(model, str) and model.strip()
        for model_id in (model, f"{provider}/{model}")
    )


def _without_comments(text: str) -> str:
    """``text`` without closed HTML comments, whose removal can join the halves of a key."""
    first, *rest = text.split("<!--")
    return first + "".join(part.partition("-->")[2] if "-->" in part else f"<!--{part}" for part in rest)


def _names_a_model(key: str, *, longest: int = _MAX_KEY_WORDS) -> bool:
    words = _WORD.findall(_BRACKETED.sub("", key).casefold())
    return 0 < len(words) <= longest and any("model" in word for word in words)


def _is_lone_key(cell: str) -> bool:
    """True for ``Reviewer model`` alone, whose value stands in the next cell or line."""
    words = _WORD.findall(cell.casefold())
    return _names_a_model(cell, longest=3) and words[-1] in _LONE_KEY_ENDS


def _looks_like_model_field(line: str) -> bool:
    """True when a reader could take ``line`` for a field that names a model.

    Quoted and fenced lines count too. Post: errs toward True, which only refuses a PASS.
    """
    text = _COMMIT_SCOPE.sub("", plain(line), count=1)
    if "model" not in text.casefold():
        return False
    if _MODEL_COLON.search(text) or is_model_field(line):
        return True
    if any(_is_lone_key(cell) for cell in text.split("|")):
        return True
    ended = (_KEY_END.split(part, maxsplit=1) for part in _FIELD_SEPARATOR.split(text))
    return any(len(pieces) == 2 and _names_a_model(pieces[0]) for pieces in ended)


def _strict_fields(text: str, key: str) -> int | None:
    """How many lines of ``text`` are exactly ``<key>: <configured id>``.

    Post: ``None`` when any other line looks like a model field, or a folded line continues one.
    """
    ids = configured_model_ids()
    lines = with_lf_endings(text).split("\n")
    count = 0
    for line, following in zip(lines, [*lines[1:], ""], strict=True):
        name, colon, value = line.partition(": ")
        folded = following[:1] in {" ", "\t"} and bool(following.strip())
        if name == key and colon and value in ids and not folded:
            count += 1
        elif _looks_like_model_field(line):
            return None
    return count


def _only_strict_fields(text: str, key: str) -> int | None:
    """:func:`_strict_fields`, or ``None`` when HTML comments change the answer."""
    count = _strict_fields(text, key)
    return count if count == _strict_fields(_without_comments(text), key) else None


def commit_models_are_strict(messages: Iterable[str]) -> bool:
    """True when every model-looking field in every commit message is a strict trailer.

    A message without such a field is left to the author-family rules.
    """
    return all(_only_strict_fields(message, _COMMIT_KEY) is not None for message in messages)


def review_model_is_strict(body: str, live: str) -> bool:
    """True when ``body`` holds one strict reviewer line, no other model field, and shows it.

    Pre: ``live`` is the part of ``body`` a reader sees as the publisher's own text.
    """
    return _only_strict_fields(body, _REVIEW_KEY) == 1 and _strict_fields(live, _REVIEW_KEY) == 1
