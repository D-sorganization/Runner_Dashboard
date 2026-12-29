"""Isolated panel snapshot extractor. Read an uncompressed git archive from stdin."""

from __future__ import annotations

import sys
import tarfile
from pathlib import Path


def extract(dest: Path, limit: int) -> bool:
    """Enforce the actual payload limit even when export-subst expands a tracked file."""
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for member in archive:
            if member.size < 0 or member.size > limit or member.islnk():
                return False
            limit -= member.size
            archive.extract(member, dest, filter="data")
    return True


if __name__ == "__main__":
    try:
        ok = extract(Path(sys.argv[1]), int(sys.argv[2]))
    except (OSError, ValueError, tarfile.TarError):
        ok = False
    sys.exit(0 if ok else 1)
