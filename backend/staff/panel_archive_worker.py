"""Isolated panel snapshot extractor. Read an uncompressed git archive from stdin."""

from __future__ import annotations

import ntpath
import sys
import tarfile
from pathlib import Path

MAX_ARCHIVE_MEMBERS = 50_000


def validate_non_negative_int(value: object, *, name: str) -> int:
    """Validate that a limit or cap is a non-negative integer (never a bool).

    Pre: ``value`` is an ``int`` (excluding ``bool``) with ``value >= 0``.
    Post: returns ``value`` unchanged, or raises ``ValueError``.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return value


def _is_safe_member_name(name: str) -> bool:
    """Reject empty, NUL, absolute, leading-backslash, drive-qualified, or parent-traversing paths."""
    if not isinstance(name, str) or not name or "\x00" in name:
        return False
    if name.startswith(("/", "\\")):
        return False
    if ntpath.splitdrive(name)[0]:
        return False
    parts = name.replace("\\", "/").split("/")
    if ".." in parts:
        return False
    return not any(ntpath.splitdrive(part)[0] for part in parts)


def extract(dest: Path, limit: int, max_members: int = MAX_ARCHIVE_MEMBERS) -> bool:
    """Enforce payload, member-count, member-type, and path invariants on a tar stream from stdin.

    Pre: ``limit`` and ``max_members`` are non-negative integers (booleans rejected).
    Invariant: at most ``max_members`` entries and ``limit`` total payload bytes are extracted;
    every member is a regular file or directory with a relative, non-drive, non-traversing path
    (symlinks, hard links, devices, and FIFOs are refused).
    Post: returns ``True`` only if the full stream satisfies all invariants; ``False`` fails closed.
    """
    remaining_bytes = validate_non_negative_int(limit, name="limit")
    member_cap = validate_non_negative_int(max_members, name="max_members")
    member_count = 0
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as archive:
        for member in archive:
            member_count += 1
            if member_count > member_cap:
                return False
            if member.issym() or member.islnk() or not (member.isfile() or member.isdir()):
                return False
            if not _is_safe_member_name(member.name):
                return False
            if member.size < 0 or member.size > remaining_bytes:
                return False
            remaining_bytes -= member.size
            archive.extract(member, dest, filter="data")
    return True


if __name__ == "__main__":
    try:
        if len(sys.argv) not in (3, 4):
            raise ValueError("expected <dest> <limit> [max_members]")
        max_members_arg = int(sys.argv[3]) if len(sys.argv) == 4 else MAX_ARCHIVE_MEMBERS
        ok = extract(Path(sys.argv[1]), int(sys.argv[2]), max_members=max_members_arg)
    except (OSError, ValueError, tarfile.TarError):
        ok = False
    sys.exit(0 if ok else 1)
