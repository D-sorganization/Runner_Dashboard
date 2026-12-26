"""Report Ruff ERA001 only on Python lines added between the event base and HEAD."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from collections.abc import Iterator

LOG = logging.getLogger(__name__)
HUNK = re.compile(rb"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args])


def changed_python(base: str) -> Iterator[tuple[str, str | None, str]]:
    """Yield path and blob IDs. NUL delimiters preserve whitespace and rename pairs."""
    revision = git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip().decode("ascii")
    raw = git(
        "diff",
        "--raw",
        "-z",
        "--no-abbrev",
        "--find-renames",
        "--diff-filter=AMRT",
        revision,
        "HEAD",
        "--",
        "*.py",
        "*.pyi",
    )
    records = iter(raw.split(b"\0"))
    for header in records:
        if not header:
            break
        old_mode, mode, old, new, status = header.split()
        name = next(records)
        if status.startswith(b"R"):
            name = next(records)
        if mode.startswith(b"100"):  # Only regular files, never symlink targets or submodules.
            before = old.decode("ascii") if old_mode.startswith(b":100") else None
            yield os.fsdecode(name), before, new.decode("ascii")


def added_ranges(old: str, new: str) -> list[range]:
    patch = git("diff", "--no-ext-diff", "--no-textconv", "--unified=0", "--no-color", old, new)
    return [range(int(start), int(start) + int(count or 1)) for start, count in HUNK.findall(patch)]


def violations(name: str, blob: str) -> Iterator[int]:
    # Check the complete source so that comments inside strings retain their context.
    output = subprocess.check_output(
        [
            sys.executable,
            "-I",
            "-m",
            "ruff",
            "check",
            "--isolated",
            "--select",
            "ERA001",
            "--output-format=json",
            "--exit-zero",
            f"--stdin-filename={name}",
            "-",
        ],
        input=git("cat-file", "blob", blob),
    )
    for finding in json.loads(output):
        if finding["code"] == "ERA001":
            yield finding["location"]["row"]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", required=True, help="Base commit for the checked-out PR merge or merge group")
    args = parser.parse_args()
    mode = os.environ.get("ERA001_MODE", "report")
    if mode not in {"report", "block"}:
        parser.error("ERA001_MODE must be report or block")

    findings = 0
    try:
        for name, old, new in changed_python(args.base):
            if old == new:
                continue
            ranges = added_ranges(old, new) if old else None
            for row in violations(name, new):
                if ranges is None or any(row in lines for lines in ranges):
                    # Keep arbitrary Git paths on one log line and out of workflow commands.
                    safe_name = name.encode("unicode_escape").decode("ascii")
                    sys.stdout.write(f"Ruff {safe_name}:{row}: ERA001 found commented-out code\n")
                    findings += 1
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        LOG.error("ERA001 scan failed: %s", exc)
        return 2

    sys.stdout.write(f"ERA001 mode={mode} findings={findings}\n")
    return int(mode == "block" and findings > 0)


if __name__ == "__main__":
    raise SystemExit(main())
