"""Shared fixture bodies for exact-head review tests (#4885).

A GitHub ``APPROVED`` state alone is not an exact-head verdict for the merge shepherd or
``automerge_guard``: the review body must carry the acceptance-review marker and a
``PASS@<sha>`` pinned to the reviewed commit. Fixtures that model an approval use this.
"""

from __future__ import annotations


def explicit_pass_body(sha: str, model: str = "claude-sonnet-4-6") -> str:
    """The canonical marker body of an independent exact-head PASS at ``sha``."""
    return f"## Independent Exact-Head Acceptance Review (desk-review / `{model}`)\n\nVERDICT: PASS@{sha}\n"
