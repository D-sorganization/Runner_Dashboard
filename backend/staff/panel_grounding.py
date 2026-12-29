"""Read-only repository grounding for expert panels (#2511).

A panel seat that cites code needs to read it. When a panel names ``repos``, the engine builds one
disposable snapshot of each repository's ``origin/main`` (``git archive``: tracked files only, no
``.git``, no link back to the checkout) and runs every seat with that directory as its working
directory. Seats keep their provider's read-only chat flag and get only read tools, so a snapshot
can neither be written to nor leak credentials from the checkout's git config.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

from staff.cli_projects import PANEL_SCRATCH_PREFIX

log = logging.getLogger("dashboard.staff.panel_grounding")

__all__ = ["GROUNDING_DIR", "GROUNDING_REFS", "GROUNDING_TOOLS", "build_snapshot", "remove_snapshot"]

# Per-panel snapshot directory; set by ``run_panel`` so ``default_turn_runner`` keeps its signature.
GROUNDING_DIR: ContextVar[str | None] = ContextVar("panel_grounding_dir", default=None)
GROUNDING_TOOLS: tuple[str, ...] = ("view_file", "search_code", "list_files")  # keys of CHAT_READ_ONLY_TOOLS
GROUNDING_REFS: tuple[str, ...] = ("origin/main", "main")
MAX_SNAPSHOT_BYTES = 400 * 1024 * 1024
ARCHIVE_TIMEOUT_SECONDS = 120.0


def _snapshot_commit(root: Path) -> str | None:
    """Pin the first available ref before sizing it. Only a missing ref permits fallback."""
    git = ["git", "-C", str(root)]
    for ref in GROUNDING_REFS:
        resolved = subprocess.run(  # noqa: S603
            [*git, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            timeout=ARCHIVE_TIMEOUT_SECONDS,
            check=False,
        )
        if resolved.returncode == 1:
            continue
        resolved.check_returncode()
        commit = resolved.stdout.strip().decode("ascii")
        sizes = subprocess.run(  # noqa: S603
            [*git, "ls-tree", "-r", "--format=%(objectsize)", commit],
            capture_output=True,
            timeout=ARCHIVE_TIMEOUT_SECONDS,
            check=True,
        )
        # Gitlinks have no archived contents and report "-" instead of a size.
        total = sum(int(size) for size in sizes.stdout.splitlines() if size != b"-")
        if total > MAX_SNAPSHOT_BYTES:
            log.warning(
                "panel grounding snapshot of %s@%s exceeds %d bytes; skipped", root.name, ref, MAX_SNAPSHOT_BYTES
            )
            return None
        return commit
    return None


def _extract_archive(root: Path, ref: str, dest: Path) -> bool:
    """Pipe git directly into a separate interpreter. Both children must exit successfully."""
    dest.mkdir(parents=True, exist_ok=True)
    worker = Path(__file__).with_name("panel_archive_worker.py")
    deadline = time.monotonic() + ARCHIVE_TIMEOUT_SECONDS

    def remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    with subprocess.Popen(  # noqa: S603
        ["git", "-C", str(root), "archive", "--format=tar", ref],  # noqa: S607
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as producer:
        try:
            # run kills and waits for the extractor on timeout. No Python copy loop in the hub.
            result = subprocess.run(  # noqa: S603
                [sys.executable, "-I", "-S", str(worker), str(dest), str(MAX_SNAPSHOT_BYTES)],
                stdin=producer.stdout,
                timeout=remaining(),
                check=False,
            )
            return result.returncode == 0 and producer.wait(timeout=remaining()) == 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("panel grounding snapshot of %s@%s failed: %s", root.name, ref, exc)
            return False
        finally:
            if producer.poll() is None:
                producer.kill()  # Popen.__exit__ waits even if the consumer failed before reading.


def build_snapshot(repos: dict[str, Path]) -> str | None:
    """Snapshot each repo's origin/main (else main) under one new directory; return it, or None if none worked.

    Pre: ``repos`` maps fleet repository names to local checkouts.
    Post: ``<dir>/<repo>/...`` holds tracked files only; repos that could not be snapshotted are absent.
    The caller owns the directory and must pass it to :func:`remove_snapshot`.
    """
    base = Path(tempfile.mkdtemp(prefix=PANEL_SCRATCH_PREFIX))
    built = 0
    for name, root in repos.items():
        dest = base / name
        try:
            commit = _snapshot_commit(root)
            if commit and _extract_archive(root, commit, dest):
                built += 1
                continue
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            log.warning("panel grounding snapshot of %s failed: %s", name, exc)
        shutil.rmtree(dest, ignore_errors=True)
    if built == 0:
        shutil.rmtree(base, ignore_errors=True)
        return None
    return str(base)


def remove_snapshot(path: str | None) -> None:
    """Delete a snapshot directory; never raises."""
    if path:
        shutil.rmtree(path, ignore_errors=True)
