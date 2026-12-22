#!/usr/bin/env python3
"""Extract repository file paths from an issue body for anti-phantom Rule 3.

HTTP route literals such as ``/api/v1/metrics/weekly-summary`` must not be treated
as repo paths (they are not ``api/v1/...`` files on disk). Change fragments under
``changes/`` are repo files and must count, or a PR that fixes those fragments
fails Rule 3 (#4393). Prose slash-pairs such as "explicit tests/gates" or "through
tests/source" are English, not paths (#4777): a kept token must end in a file
extension or an explicit directory slash, or no PR can ever satisfy Rule 3.
Every shipped source root must be in the vocabulary for the same reason: the guard
logic the deploy artifact runs lives in ``shared_scripts/`` and ``scripts/``, and
while both were invisible Rule 3 told the PR implementing #4804 that it touched
none of the paths its own issue named. ``config/`` ships the same way (the
agent principals the backend loads live there), so it is in the vocabulary too.
An extensionless repository path is a third shape: ``backend/staff/wrappers/gh``
is an executable with no dot in its last segment, so the extension test alone made
Rule 3 blind to the very file the PR closing #5210 changed. Such a token counts only
as a whole inline-code span deep enough to be a path, which keeps prose and URL
route literals out.
"""

from __future__ import annotations

import re
import sys

_REPO_PATH = re.compile(
    r"(?:backend|frontend/src|src|scripts|shared_scripts|tests|rust_core|changes|config)/[A-Za-z0-9_./-]+",
)
_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]+$")
_PATH_CHAR = re.compile(r"[A-Za-z0-9_./-]")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")

#: Separators an extensionless token needs inside backticks to be a path, not prose:
#: the prose pair ``tests/gates`` has one, ``backend/staff/wrappers/gh`` has three.
_MIN_EXTENSIONLESS_DEPTH = 2


def _strip_trailing_punctuation(path: str) -> str:
    return path.rstrip(".,;)`")


def _inline_code_spans(body: str) -> set[str]:
    """Exact contents of inline-code runs: the author's own claim that a token is a path."""
    return {match.group(1) for match in _INLINE_CODE.finditer(body)}


def _is_inside_longer_path(body: str, start: int) -> bool:
    """True when the match is a slice of a longer path, e.g. ``Repository_Management/src/...``.

    Issue bodies routinely name files in sibling repositories. The ``src/`` slice of
    ``Repository_Management/src/tools/...`` is not a local file, so counting it made
    Rule 3 unsatisfiable for the PR that closes the issue (#5116).
    """
    return start > 0 and bool(_PATH_CHAR.match(body[start - 1]))


def _is_path_like(token: str, *, quoted: bool) -> bool:
    """True for file references, explicit directories, and quoted nested extensionless paths.

    ``quoted`` is exact span alignment, so a route literal such as
    ``/backend/api/v1/metrics`` never equals its backticked span and stays a URL.
    """
    if token.endswith("/") or _FILE_EXTENSION.search(token):
        return True
    return quoted and token.count("/") >= _MIN_EXTENSIONLESS_DEPTH


def issue_body_repo_paths(body: str) -> list[str]:
    """Sorted unique repo-relative paths mentioned in ``body``."""
    quoted = _inline_code_spans(body)
    cleaned: set[str] = set()
    for match in _REPO_PATH.finditer(body):
        if _is_inside_longer_path(body, match.start()):
            continue
        token = _strip_trailing_punctuation(match.group())
        if _is_path_like(token, quoted=match.group() in quoted):
            cleaned.add(token)
    return sorted(cleaned)


def main() -> None:
    print("\n".join(issue_body_repo_paths(sys.stdin.read())))


if __name__ == "__main__":
    main()
