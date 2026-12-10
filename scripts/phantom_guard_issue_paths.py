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
"""

from __future__ import annotations

import re
import sys

_REPO_PATH = re.compile(
    r"(?:backend|frontend/src|src|scripts|shared_scripts|tests|rust_core|changes|config)/[A-Za-z0-9_./-]+",
)
_FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]+$")
_PATH_CHAR = re.compile(r"[A-Za-z0-9_./-]")


def _strip_trailing_punctuation(path: str) -> str:
    return path.rstrip(".,;)`")


def _is_inside_longer_path(body: str, start: int) -> bool:
    """True when the match is a slice of a longer path, e.g. ``Repository_Management/src/...``.

    Issue bodies routinely name files in sibling repositories. The ``src/`` slice of
    ``Repository_Management/src/tools/...`` is not a local file, so counting it made
    Rule 3 unsatisfiable for the PR that closes the issue (#5116).
    """
    return start > 0 and bool(_PATH_CHAR.match(body[start - 1]))


def _is_path_like(token: str) -> bool:
    """True for file references (extension) and explicit directory references (trailing slash)."""
    return token.endswith("/") or bool(_FILE_EXTENSION.search(token))


def issue_body_repo_paths(body: str) -> list[str]:
    """Sorted unique repo-relative paths mentioned in ``body``."""
    cleaned = {
        _strip_trailing_punctuation(match.group())
        for match in _REPO_PATH.finditer(body)
        if not _is_inside_longer_path(body, match.start())
    }
    return sorted(p for p in cleaned if _is_path_like(p))


def main() -> None:
    print("\n".join(issue_body_repo_paths(sys.stdin.read())))


if __name__ == "__main__":
    main()
