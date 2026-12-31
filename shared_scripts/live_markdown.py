"""The lines of a comment that a reader sees as live text (RM #3436, RD #5615).

This errs toward hiding: when Markdown is ambiguous the line is dropped, so a
caller looking for an approval can only refuse more. Do not use it to search for
objections, where a dropped line would let a pull through.
"""

from __future__ import annotations

import re

#: A ``` or ~~~ opener, also on a list-item line. ```` ```x``` ```` is inline code.
_FENCE = re.compile(
    r"^(?P<prefix>[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*)"
    r"(?P<marks>`{3,}(?=[^`]*$)|~{3,})"
)
_INDENTED = re.compile(r"^(?: {4}| {0,3}\t)")
#: A ``>`` line, also one that opens inside a list item.
_QUOTED = re.compile(r"^[ \t]*(?:(?:[-+*]|\d{1,9}[.)])[ \t]+)*>")
_CODE_SPAN = re.compile(r"`[^`]*`")
_COMMENT_OPEN = "<!--"
_COMMENT_CLOSE = "-->"
#: HTML elements whose content is quoted, preformatted or not shown.
_HTML_TAG = re.compile(r"<(?P<closing>/?)(?:pre|blockquote|script|style|textarea)\b", re.IGNORECASE)
#: Markdown ends a line only at CRLF, CR or LF. ``str.splitlines`` also splits at the
#: characters below, so half of a line such as ``NOT\fPASS`` would read as a whole one.
_LINE_ENDING = re.compile(r"\r\n?|\n")
#: Every other line separator and control character, except the tab.
_STRAY_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")


def with_lf_endings(text: str) -> str:
    """``text`` with each CRLF, CR and LF line ending written as LF."""
    return _LINE_ENDING.sub("\n", text)


def has_stray_control(text: str) -> bool:
    """True when ``text`` holds a line separator or control character that Markdown does not end a line at."""
    return _STRAY_CONTROL.search(text) is not None


class _Blocks:
    """The fence, HTML comment and HTML elements still open between lines."""

    def __init__(self) -> None:
        self._fence: re.Pattern[str] | None = None
        self._comment = False
        self._elements = 0

    @property
    def hiding(self) -> bool:
        return self._fence is not None or self._comment or self._elements > 0

    def read(self, line: str) -> None:
        """Advance past ``line``, including a block it closes and then reopens."""
        if self._fence is not None:
            if self._fence.search(line):
                self._fence = None
            return
        fence = None if self.hiding else _FENCE.match(line)
        if fence:
            column = len(fence["prefix"].expandtabs(4))
            marks = fence["marks"]
            self._fence = re.compile(rf"^ {{{column},{column + 3}}}{marks[0]}{{{len(marks)},}}[ \t]*$")
            return
        self._read_html(line if self.hiding else _CODE_SPAN.sub("", line))

    def _read_html(self, rest: str) -> None:
        while rest:
            if self._comment:
                _, closed, rest = rest.partition(_COMMENT_CLOSE)
                self._comment = not closed
                continue
            markup, opened, rest = rest.partition(_COMMENT_OPEN)
            for tag in _HTML_TAG.finditer(markup):
                self._elements = max(0, self._elements + (-1 if tag["closing"] else 1))
            self._comment = bool(opened)


def live_markdown(text: str) -> str:
    """Drop code blocks, HTML comments, quoting HTML elements and quoted text.

    Pre: ``text`` is raw comment Markdown. Post: only lines outside those blocks
    remain, in order; an unclosed block hides everything after it. An unprefixed
    line can continue a ``>`` paragraph, so a quote lasts to the next blank line.
    """
    kept: list[str] = []
    blocks = _Blocks()
    quoted = False
    for line in with_lf_endings(text).split("\n"):
        was_hiding = blocks.hiding
        blocks.read(line)
        if was_hiding or blocks.hiding:
            continue
        quoted = bool(_QUOTED.match(line)) or (quoted and bool(line.strip()))
        if not quoted and not _INDENTED.match(line):
            kept.append(line)
    return "\n".join(kept)
