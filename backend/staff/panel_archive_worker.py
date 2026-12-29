"""Isolated panel snapshot extractor. Read an uncompressed git archive from stdin."""

from __future__ import annotations

import sys
import tarfile
from pathlib import Path, PureWindowsPath
from typing import Self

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
    """Require canonical slash-separated components that work on both supported platforms."""
    if not isinstance(name, str) or any(ch in '\\:*?"<>|' or ord(ch) < 32 for ch in name):
        return False
    return all(
        part and not part.endswith((" ", ".")) and not PureWindowsPath(part).is_reserved() for part in name.split("/")
    )


def _ordinary_member(member: tarfile.TarInfo) -> bool:
    """Only Git's regular files and empty directory entries belong in a snapshot."""
    if member.isdir():
        return member.size == 0
    return member.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and member.sparse is None


class _GitMember(tarfile.TarInfo):
    """Reject damaged headers that tarfile otherwise treats as the end of a partial archive."""

    @classmethod
    def fromtarfile(cls, archive: tarfile.TarFile) -> Self:
        # Some tarfile releases parse headers internally without calling frombuf.
        # Catch corruption before TarFile.next can treat it as a clean stop.
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:  # type: ignore[attr-defined]  # Missing from typeshed.
            raise  # First zero block. extract checks the second.
        except tarfile.HeaderError as exc:
            raise tarfile.ReadError("invalid archive header") from exc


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
    seen: set[str] = set()
    try:
        with tarfile.open(fileobj=sys.stdin.buffer, mode="r|", tarinfo=_GitMember) as archive:
            for member in archive:
                if len(seen) >= member_cap or member.name in seen:
                    return False
                if not _ordinary_member(member) or not _is_safe_member_name(member.name):
                    return False
                if member.size < 0 or member.size > remaining_bytes:
                    return False
                seen.add(member.name)
                remaining_bytes -= member.size
                archive.extract(member, dest, filter="data")
            # Git writes two zero blocks. Iteration consumes only the first.
            stream = archive.fileobj
            return stream is not None and stream.read(tarfile.BLOCKSIZE) == bytes(tarfile.BLOCKSIZE)
    except tarfile.TarError:
        return False


if __name__ == "__main__":
    try:
        if len(sys.argv) not in (3, 4):
            raise ValueError("expected <dest> <limit> [max_members]")
        max_members_arg = int(sys.argv[3]) if len(sys.argv) == 4 else MAX_ARCHIVE_MEMBERS
        ok = extract(Path(sys.argv[1]), int(sys.argv[2]), max_members=max_members_arg)
    except (OSError, ValueError, tarfile.TarError):
        ok = False
    sys.exit(0 if ok else 1)
