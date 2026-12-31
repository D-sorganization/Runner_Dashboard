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
#: A run of backticks up to the next run of the same length.
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)")
_COMMENT_OPEN = "<!--"
_COMMENT_CLOSE = "-->"
#: HTML elements whose content is quoted, preformatted or not shown. ``clean`` is absent when
#: the tag is cut short, self-closed or has unusual attributes. ASCII, as ``s`` matches U+017F.
_HTML_TAG = re.compile(
    r"<(?P<closing>/?)(?P<name>pre|blockquote|script|style|textarea)\b"
    r"(?P<clean>(?:[ \t]+[a-z][\w-]*(?:=(?:\"[^\"<>]*\"|'[^'<>]*'|[\w-]+))?)*[ \t]*>)?",
    re.IGNORECASE | re.ASCII,
)
#: A line whose closing tag may be code or belong to a nested quote or list.
_NESTED = re.compile(r"^(?: {4}| {0,3}\t|[ \t]*(?:[-+*>]|\d{1,9}[.)]))")
#: A line that may start a raw HTML block, where backticks are plain text.
_RAW_HTML = re.compile(r"^[ \t]*(?:(?:[-+*>]|\d{1,9}[.)])[ \t]*)*<")
#: A whole tag of any name, then the start of one. A tag left open swallows the next lines.
_ANY_TAG = re.compile(r"<[a-z/!?](?:\"[^\"]*\"|'[^']*'|[^<>\"'])*>", re.IGNORECASE | re.ASCII)
_TAG_START = re.compile(r"<[a-z/!?]", re.IGNORECASE | re.ASCII)
_COMMENT_BLOCK = re.compile(r"^ {0,3}<!--")
#: ``<?``, ``<!X`` and ``<![CDATA[`` blocks end at different places in Markdown and HTML.
_DECLARATION = re.compile(r"<[?!]")
_ESCAPED_TAG = re.compile(r"\\<")
#: Markdown ends a line only at CRLF, CR or LF. ``str.splitlines`` also splits at the
#: characters below, so half of a line such as ``NOT\fPASS`` would read as a whole one.
_LINE_ENDING = re.compile(r"\r\n?|\n")
#: Every other line separator and control character, except the tab.
_STRAY_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u2028\u2029]")


def with_lf_endings(text: str) -> str:
    """``text`` with each CRLF, CR and LF line ending written as LF."""
    return _LINE_ENDING.sub("\n", text)


def is_blank(line: str) -> bool:
    """True when ``line`` is blank in Markdown: only spaces and tabs, no other Unicode whitespace."""
    return not line.strip(" \t")


def is_quoted(line: str) -> bool:
    """True when ``line`` starts a ``>`` quote, also one inside a list item."""
    return _QUOTED.match(line) is not None


def has_stray_control(text: str) -> bool:
    """True when ``text`` holds a line separator or control character that Markdown does not end a line at."""
    return _STRAY_CONTROL.search(text) is not None


class _Blocks:
    """The fence, HTML comment and HTML elements still open between lines.

    Markup that Markdown and HTML could read differently is ambiguous, and an
    ambiguous body stays hidden to its end.
    """

    def __init__(self) -> None:
        self._fence: re.Pattern[str] | None = None
        self._fence_column = 0
        self._comment = False
        self._open: list[str] = []
        self._ambiguous = False
        #: Backticks may be plain text until the next blank line.
        self._raw = False

    @property
    def hiding(self) -> bool:
        return self._ambiguous or self._fence is not None or self._comment or bool(self._open)

    def read(self, line: str) -> None:
        """Advance past ``line``, including a block it closes and then reopens."""
        if self._ambiguous:
            return
        if self._fence is not None:
            self._read_fenced(line, self._fence)
            return
        if is_blank(line):
            self._raw = False
            return
        in_html = self._raw
        self._raw = self._raw or bool(_RAW_HTML.match(line)) or "\\`" in line
        fence = None if self.hiding else _FENCE.match(line)
        if fence:
            self._open_fence(fence)
            return
        was_open, was_comment = bool(self._open), self._comment
        text = line if self.hiding or self._raw else _CODE_SPAN.sub("", line)
        if was_open and _NESTED.match(line) and _HTML_TAG.search(line):
            self._ambiguous = True
        self._read_html(text)
        self._raw = self._raw or "`" in text
        if (was_open or self._open or _HTML_TAG.search(text)) and ("`" in text or "~~~" in text):
            # A closing tag on this line or a later one may be code.
            self._ambiguous = True
        if self._comment and (_COMMENT_OPEN if was_comment else _COMMENT_CLOSE) in line:
            self._ambiguous = True
        if self._comment and not was_comment and (in_html or not _COMMENT_BLOCK.match(line)):
            # Only a comment that starts its own block is sure to run on to ``-->``.
            self._ambiguous = True

    def _open_fence(self, fence: re.Match[str]) -> None:
        if self._raw:
            self._ambiguous = True
            return
        column = len(fence["prefix"].expandtabs(4))
        marks = fence["marks"]
        # Outside a list item a closer has at most three spaces.
        limit = 3 if column < 4 and not fence["prefix"].strip() else column + 3
        self._fence = re.compile(rf"^ {{{column},{limit}}}{marks[0]}{{{len(marks)},}}[ \t]*$")
        self._fence_column = column

    def _read_fenced(self, line: str, fence: re.Pattern[str]) -> None:
        if fence.search(line):
            self._fence = None
        elif self._fence_column and not is_blank(line):
            # An indented fence may be an indented code block, and a line left of it ends its list item.
            indent = len(line.expandtabs(4)) - len(line.expandtabs(4).lstrip(" "))
            if indent < self._fence_column or _TAG_START.search(line) or _FENCE.match(line):
                self._ambiguous = True

    def _read_html(self, rest: str) -> None:
        while rest and not self._ambiguous:
            if self._comment:
                content, closed, rest = rest.partition(_COMMENT_CLOSE)
                self._comment = not closed
                # HTML also ends a comment at ``--!>``, so a tag inside may be live.
                self._ambiguous = "--!>" in content or _HTML_TAG.search(content) is not None
                continue
            markup, opened, rest = rest.partition(_COMMENT_OPEN)
            self._read_tags(markup)
            self._comment = bool(opened)
            # HTML ends ``<!-->`` and ``<!--->`` at once. Inside an element ``<!--`` may be text.
            if opened and (self._open or rest.startswith((">", "->")) or markup.endswith("\\")):
                self._ambiguous = True

    def _read_tags(self, markup: str) -> None:
        """Open and close elements. A close must match the innermost open element."""
        end = 0
        for tag in _HTML_TAG.finditer(markup):
            self._read_between(markup[end : tag.start()])
            end = tag.end()
            name = tag["name"].lower()
            if tag["clean"] is None:
                self._ambiguous = True
            elif not tag["closing"]:
                self._open.append(name)
            elif self._open and self._open[-1] == name:
                self._open.pop()
            else:
                self._ambiguous = True
        self._read_between(markup[end:])
        if (
            _DECLARATION.search(markup)
            or _TAG_START.search(_ANY_TAG.sub("", markup))
            or (_ESCAPED_TAG.search(markup) and _HTML_TAG.search(markup))
        ):
            self._ambiguous = True

    def _read_between(self, text: str) -> None:
        """Other markup inside an open element could hold a closing tag as attribute text."""
        if self._open and "<" in text:
            self._ambiguous = True


def live_markdown(text: str) -> str:
    """Drop code blocks, HTML comments, quoting HTML elements and quoted text.

    Pre: ``text`` is raw comment Markdown. Post: only lines outside those blocks
    remain, in order; an unclosed or ambiguous block hides everything after it. An
    unprefixed line can continue a ``>`` paragraph, even one that opened inside
    another block, so a quote lasts to the next blank line.
    """
    kept: list[str] = []
    blocks = _Blocks()
    quoted = False
    for line in with_lf_endings(text).split("\n"):
        was_hiding = blocks.hiding
        blocks.read(line)
        quoted = is_quoted(line) or (quoted and not is_blank(line))
        if was_hiding or blocks.hiding:
            continue
        if not quoted and not _INDENTED.match(line):
            kept.append(line)
    return "\n".join(kept)
