"""External subprocess tar stream extractor for panel grounding (#5543).

Runs outside the Runner Dashboard Python process so extracting large repositories
never holds the main server GIL. Uses only the Python standard library so it can
be invoked directly by file path with no PYTHONPATH requirements.
"""

from __future__ import annotations

import argparse
import sys
import tarfile
from collections.abc import Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO

EXIT_OK = 0
EXIT_OVERSIZED = 42
EXIT_EXTRACT_ERROR = 43


def _is_absolute_member_name(name: str) -> bool:
    """Return True if a tar member path is absolute under POSIX or Windows rules."""
    return name.startswith(("/", "\\")) or PurePosixPath(name).is_absolute() or PureWindowsPath(name).is_absolute()


def extract_tar_stream(stream: BinaryIO, dest: Path, max_bytes: int) -> int:
    """Safely extract a streaming tar archive from ``stream`` into ``dest``.

    Pre: ``max_bytes >= 0``.
    Post: returns ``EXIT_OK`` only if all members passed ``filter="data"`` and their
    cumulative size stayed within ``max_bytes``; returns ``EXIT_OVERSIZED`` if the
    byte budget is exceeded and ``EXIT_EXTRACT_ERROR`` on unsafe or corrupt archives.
    """
    if max_bytes < 0:
        raise ValueError(f"max_bytes must be non-negative, got {max_bytes}")
    dest.mkdir(parents=True, exist_ok=True)
    total = 0
    try:
        with tarfile.open(fileobj=stream, mode="r|") as tar:
            for member in tar:
                if _is_absolute_member_name(member.name):
                    raise tarfile.TarError(f"absolute tar member path rejected: {member.name}")
                total += max(member.size, 0)
                if total > max_bytes:
                    sys.stderr.write(f"archive exceeded {max_bytes} bytes\n")
                    return EXIT_OVERSIZED
                tar.extract(member, dest, filter="data")
    except (tarfile.TarError, OSError) as exc:
        sys.stderr.write(f"{exc}\n")
        return EXIT_EXTRACT_ERROR
    return EXIT_OK


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point reading a raw tar stream from stdin."""
    parser = argparse.ArgumentParser(description="Safe streaming tar extractor for panel grounding.")
    parser.add_argument("--dest", type=Path, required=True)
    parser.add_argument("--max-bytes", type=int, required=True)
    args = parser.parse_args(argv)
    if args.max_bytes < 0:
        sys.stderr.write(f"invalid --max-bytes: {args.max_bytes}\n")
        return EXIT_EXTRACT_ERROR
    return extract_tar_stream(sys.stdin.buffer, args.dest, args.max_bytes)


if __name__ == "__main__":
    raise SystemExit(main())
