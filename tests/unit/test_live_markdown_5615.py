"""Text that only looks live to a shared-login PASS check (review 6571533633, #5615).

A line of other Unicode whitespace is not blank, and a tag that does not match the
innermost open element closes nothing. Anything ambiguous must refuse the PASS.
"""

from __future__ import annotations

import pytest

from shared_scripts.independent_exact_head_review import (
    SharedLoginEvidence,
    parse_github_reviews,
    parse_issue_comments,
    shared_login_pass,
)
from shared_scripts.live_markdown import live_markdown
from tests.unit.test_general_bot_exact_head_pass_5615 import (
    CODEX,
    HEAD,
    _body,
    _commit,
    _on_comments,
    _on_reviews,
    _post,
)

pytestmark = pytest.mark.unit

#: Whitespace to ``str.strip`` but not to Markdown, then zero-width characters.
NOT_BLANK = [
    *("\u00a0", "\u1680", "\u2000", "\u2003", "\u2007", "\u2009", "\u200a", "\u202f", "\u205f", "\u3000"),
    *("\u200b", "\u2060", "\ufeff"),
]


def _counts(body: str) -> set[bool]:
    """Whether each of the five paths that can clear the gate accepts ``body``."""
    post, review = _post(body), _post(body, state="APPROVED")
    evidence = SharedLoginEvidence(HEAD, [_commit()], [post])
    return {
        _on_comments([_commit()], post),
        _on_reviews([_commit()], post),
        shared_login_pass(post, author_login=CODEX, evidence=evidence) is not None,
        bool(parse_issue_comments([post], author_login=CODEX, evidence=evidence)),
        bool(parse_github_reviews([review], author_login=CODEX, evidence=evidence)),
    }


@pytest.mark.parametrize("space", NOT_BLANK, ids=ascii)
@pytest.mark.parametrize("line", ["{}", " {}\t", "{0}{0}"], ids=["alone", "padded", "twice"])
def test_other_unicode_whitespace_does_not_end_a_quote(space: str, line: str) -> None:
    assert _counts(_body().replace("Verdict:", f"> example\n{line.format(space)}\nVerdict:")) == {False}


@pytest.mark.parametrize("blank", ["", " ", "\t", " \t "], ids=ascii)
def test_spaces_and_tabs_end_a_quote(blank: str) -> None:
    assert _counts(_body().replace("Verdict:", f"> example\n{blank}\nVerdict:")) == {True}


@pytest.mark.parametrize(
    "before",
    [
        "<pre>\n</blockquote>",
        "<blockquote>\n</pre>",
        "<pre></blockquote>",
        "<pre>\n<blockquote>\n</pre>",
        "<pre>\n<blockquote>\n</pre>\n</blockquote>",
        "<script>\n<pre>\n</script>",
        "</pre>",
        "</blockquote>\n<pre>\n</pre>",
        "<pre>\n</pre>\n</pre>",
        "<pre>\n</pre-x>",
        "<pre>\n</prefix>",
        "<pre>\n</pre\u00a0>",
        "<pre>\n</pre",
        "<pre>\n</ pre>",
        "<script>\n</\u017fcript>",
        "<blockquote>\n</bloc\u212aquote>",
    ],
)
def test_close_that_does_not_match_the_innermost_element_is_refused(before: str) -> None:
    assert _counts(f"{before}\n{_body()}") == {False}


@pytest.mark.parametrize(
    "before",
    [
        '<pre title="</pre>">',
        '<pre title="> </pre>">',
        '<pre>\n<img alt="</pre>">',
        '<pre>\n<img alt="\n</pre>\n">',
        "<pre/>",
        "<pre\nclass=x>\n</pre>",
        "<blockquote>\n\n~~~\n</blockquote>\n~~~",
        "<blockquote>\n\n`</blockquote>`",
        "<blockquote>\n\n    </blockquote>",
        "<blockquote>\n\n-     </blockquote>",
        "<blockquote>\n\n> </blockquote>",
        "<blockquote>\n\n\\</blockquote>",
        "x <pre>\n<!-- </pre> -->",
        "<textarea>\n<!-- </textarea><pre> --></textarea>",
    ],
)
def test_close_that_is_not_a_tag_closes_nothing(before: str) -> None:
    assert live_markdown(f"{before}\n{_body()}") == ""
    assert _counts(f"{before}\n{_body()}") == {False}


@pytest.mark.parametrize(
    "before",
    [
        "<!--> <pre> -->",
        "<!---> <pre> -->",
        "<!-- --!> <pre> -->",
        "<!--\n--!> <pre>\n-->",
        "\\<!-- <pre> -->",
        "\\` <pre> `",
        "`` ` `` <pre> `",
        "a `\nb ` <pre> `",
        "<div>`<pre>`",
        "<div>\n`<pre>`",
        "<div>\n```\n<pre>\n```",
        "- ```\n<pre>\n  ```",
        "    ```\n<pre>\n    ```",
        "<!-->\n> example\n-->",
        "x <pre>\n> example\nstill </pre>",
        "x <pre>`</pre>",
        "- <!--\n-->",
        '<div><b title="',
        "x <!--\n```-->",
        "<div>\n<!--\n\n-->",
        "<!-- a --> <!--\n-->",
        "    ```\n```\nx\n    ```",
        " ```\n    ```\n",
        "- ```\nfoo\n  ```",
        "1. Run:\n   ```\nfoo\n   ```",
        "<?x>\n\n`<pre>`",
        "<![CDATA[x>\n\n`<pre>`",
        "<!X>\n\n`<pre>`",
        '    ```\n```\n<b title="\n    ```',
        'x <b title=">',
        "<div><prefix",
    ],
)
def test_opener_that_only_looks_hidden_is_refused(before: str) -> None:
    assert _counts(f"{before}\n{_body()}") == {False}


@pytest.mark.parametrize(
    "before",
    [
        "<pre>\nexample\n</pre>\n",
        "<PRE>\nexample</pre >\n",
        "<pre lang=\"text\" class='a'>\nexample\n</pre>\n",
        "<blockquote>\n<pre>\nexample\n</pre>\n</blockquote>\n",
        "<pre>a</pre> <blockquote>b</blockquote>\n",
        "Compare `<pre>` with ``a ` </pre>``.\n",
        "<!-- lane note -->\n",
        "<!-- lane note\n\nsecond line\n-->\n",
        "<details>\n<summary>Log</summary>\n\n```\n<pre>\n```\n\n</details>\n",
        "1. Run:\n   ```\n   pytest\n   ```\n",
    ],
)
def test_properly_closed_blocks_before_a_live_pass_still_count(before: str) -> None:
    assert _counts(f"{before}\n{_body()}") == {True}
