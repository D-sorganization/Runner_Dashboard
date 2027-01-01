"""Reads ``Key: value`` lines the way a reader sees them, however they are marked up (#5615).

The arm gate reads declared models and objections from commit messages and comments. A
line it cannot read must hold the gate, so this module accepts any list marker, bold,
code, quotes, tags, look-alike colons and invisible characters around a key. A ``>``
quote is somebody else's text and never holds a field.
"""

from __future__ import annotations

import html
import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from shared_scripts.live_markdown import is_quoted

#: Inline and block tags that only style text. Any other ``<word>`` may be a name.
_STYLE_TAG = re.compile(
    r"</?(?:a|b|big|br|code|dd|del|details|div|dl|dt|em|font|h[1-6]|i|img|input|ins|kbd|label|li|mark|ol|p|q|s"
    r"|samp|small|span|strike|strong|sub|summary|sup|table|tbody|td|th|thead|tr|tt|u|ul|var)"
    r"(?:[ \t/][^<>\n]*+)?>",
    re.IGNORECASE,
)
_MARKUP = re.compile(r"[*`~]")
_LOOKALIKE_COLON = re.compile("[\u2236\ua789\u02d0]")
#: What may precede a key: list markers of any kind, a task box, a heading, an emoji code,
#: a short comment or any punctuation. Possessive, so a long line costs linear time.
LEAD = r"(?:<!--(?:(?!-->).){0,200}-->|\[x\]|:[a-z0-9_+-]+:|[\W\d_])*+"
#: What may stand between a key and its colon, such as ``(self-reported)``.
_GAP = r"(?:\([^():]*\)|[^\w:]|_)*+"
#: What ends a key instead of a colon when the key can mean nothing else: a dash, ``=``, a cell or ``is``.
_LOOSE_END = r"(?:[^\w:=|\u2013\u2014-]*+(?:[=|\u2013\u2014]|(?<=[ \t])-(?=[ \t]))|[ \t]+(?:is|was)\b)"
#: A mark that ends one field and starts the next on the same line.
_SEPARATOR = r"[|;\u00b7\u2022][^\w|;\u00b7\u2022]*+"


def plain(text: str) -> str:
    """``text`` as it is displayed: no styling marks, style tags or invisible characters."""
    if "&" in text:
        text = html.unescape(text)
    if not text.isascii():
        text = unicodedata.normalize("NFKC", text)
        text = "".join(char for char in text if unicodedata.category(char) != "Cf")
        text = _LOOKALIKE_COLON.sub(":", text)
    text = re.sub(r"[\x00-\x08\x0e-\x1f\x7f]", "", text)
    return _MARKUP.sub("", _STYLE_TAG.sub("", text))


@dataclass(frozen=True)
class Field:
    """One ``key: value``. ``last`` is True when nothing else follows on its line."""

    key: str
    value: str
    last: bool = True


class FieldReader:
    """Finds the fields named by ``keys``, which maps each key to its spellings as word lists.

    A key in ``loose`` may also end at a dash, ``=``, a table cell or ``is``.
    """

    def __init__(self, keys: Mapping[str, tuple[str, ...]], *, loose: frozenset[str] = frozenset()) -> None:
        between_words = r"[\W_]*+"  # Possessive, so a long gap costs linear time.
        spellings = "|".join(
            rf"(?P<{key}>{'|'.join(words.replace(' ', between_words) for words in options)})"
            + (rf"(?:{_GAP}:|{_LOOSE_END})" if key in loose else rf"{_GAP}:")
            for key, options in keys.items()
        )
        named = rf"(?:{spellings})"
        self._opening = re.compile(LEAD + named, re.IGNORECASE)
        self._following = re.compile(r"(?<![^\W_])" + named, re.IGNORECASE)
        self._separated = re.compile(_SEPARATOR + named, re.IGNORECASE)

    def read(self, line: str) -> list[Field]:
        """Every field on ``line``, in order.

        Post: a key counts when it opens the line, follows a separator, or follows another
        field. A key inside other prose does not. A quoted line has no fields.
        """
        if is_quoted(line):
            return []
        text = plain(line)
        opening = self._opening.match(text)
        found = [opening] if opening else []
        start = opening.end() if opening else 0
        if not opening:
            separated = self._separated.search(text)
            if separated is None:
                return []
            found, start = [separated], separated.end()
        found += self._following.finditer(text, start)
        ends = [match.start() for match in found[1:]] + [len(text)]
        return [
            Field(str(match.lastgroup), text[match.end() : end], last=match is found[-1])
            for match, end in zip(found, ends, strict=True)
        ]
