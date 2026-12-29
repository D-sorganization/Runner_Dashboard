"""Read-only repository grounding for expert panels (#2511).

A panel seat that cites code needs to read it. When a panel names ``repos``, the engine builds one
disposable snapshot of each repository's ``origin/main`` (``git archive``: tracked files only, no
``.git``, no link back to the checkout) and runs every seat with that directory as its working
directory. Seats keep their provider's read-only chat flag and get only read tools, so a snapshot
can neither be written to nor leak credentials from the checkout's git config.
"""

from __future__ import annotations

import contextlib
import logging
import shutil
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from enum import Enum
from pathlib import Path

from staff.cli_projects import PANEL_SCRATCH_PREFIX
from staff.panel_grounding_extract import EXIT_OK, EXIT_OVERSIZED

log = logging.getLogger("dashboard.staff.panel_grounding")

__all__ = ["GROUNDING_DIR", "GROUNDING_REFS", "GROUNDING_TOOLS", "build_snapshot", "remove_snapshot"]

# Per-panel snapshot directory; set by ``run_panel`` so ``default_turn_runner`` keeps its signature.
GROUNDING_DIR: ContextVar[str | None] = ContextVar("panel_grounding_dir", default=None)
GROUNDING_TOOLS: tuple[str, ...] = ("view_file", "search_code", "list_files")  # keys of CHAT_READ_ONLY_TOOLS
GROUNDING_REFS: tuple[str, ...] = ("origin/main", "main")
MAX_SNAPSHOT_BYTES = 400 * 1024 * 1024
ARCHIVE_TIMEOUT_SECONDS = 120.0
_EXTRACTOR_SCRIPT = Path(__file__).resolve().with_name("panel_grounding_extract.py")


class _ExtractOutcome(Enum):
    """Result distinguishing missing refs from oversized refs and extraction failures."""

    OK = "ok"
    MISSING = "missing"
    OVERSIZED = "oversized"
    FAILED = "failed"


def _parse_ls_tree_bytes(stdout: bytes) -> int:
    """Sum tracked blob byte sizes from ``git ls-tree -r -l -z <ref>`` output."""
    total = 0
    for entry in stdout.split(b"\0"):
        if not entry:
            continue
        header, sep, _path = entry.partition(b"\t")
        if not sep:
            continue
        parts = header.split()
        if len(parts) < 4 or parts[3] == b"-":
            continue
        try:
            size = int(parts[3])
        except ValueError:
            continue
        if size > 0:
            total += size
    return total


def _check_ref_size(root: Path, ref: str, *, timeout: float) -> _ExtractOutcome:
    """Pre-check tracked object size for ``ref`` before spawning ``git archive``.

    Post: returns ``MISSING`` when the ref or repo does not exist, ``OVERSIZED`` when tracked
    object size exceeds ``MAX_SNAPSHOT_BYTES``, ``FAILED`` on timeout/OS error, else ``OK``.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "ls-tree", "-r", "-l", "-z", ref],
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        log.warning("panel grounding size check for %s@%s timed out after %.1fs", root.name, ref, timeout)
        return _ExtractOutcome.FAILED
    except OSError as exc:
        log.warning("panel grounding size check for %s@%s failed: %s", root.name, ref, exc)
        return _ExtractOutcome.FAILED

    if result.returncode != 0:
        return _ExtractOutcome.MISSING

    tracked_bytes = _parse_ls_tree_bytes(result.stdout)
    if tracked_bytes > MAX_SNAPSHOT_BYTES:
        log.warning(
            "panel grounding %s@%s tracked size %d exceeds %d bytes; skipped",
            root.name,
            ref,
            tracked_bytes,
            MAX_SNAPSHOT_BYTES,
        )
        return _ExtractOutcome.OVERSIZED
    return _ExtractOutcome.OK


def _extractor_argv(dest: Path, max_bytes: int) -> list[str]:
    """Command vector for the external out-of-GIL tar extractor subprocess."""
    return [sys.executable, str(_EXTRACTOR_SCRIPT), "--dest", str(dest), "--max-bytes", str(max_bytes)]


def _reap_process(proc: subprocess.Popen[bytes] | None) -> None:
    """Terminate (if still running), close pipes, and reap a child process."""
    if proc is None:
        return
    if proc.poll() is None:
        with contextlib.suppress(OSError):
            proc.kill()
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with contextlib.suppress(OSError):
                pipe.close()
    with contextlib.suppress(OSError):
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5.0)


def _extract_archive_outcome(root: Path, ref: str, dest: Path) -> _ExtractOutcome:
    """Extract ``ref`` of ``root`` into ``dest`` via external subprocesses outside the main GIL.

    Pre: ``MAX_SNAPSHOT_BYTES >= 0`` and ``ARCHIVE_TIMEOUT_SECONDS > 0``.
    Post: child processes are always reaped before returning.
    """
    deadline = time.monotonic() + ARCHIVE_TIMEOUT_SECONDS
    precheck = _check_ref_size(root, ref, timeout=max(0.01, ARCHIVE_TIMEOUT_SECONDS))
    if precheck is not _ExtractOutcome.OK:
        return precheck

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        log.warning("panel grounding snapshot of %s@%s timed out before extraction", root.name, ref)
        return _ExtractOutcome.FAILED

    dest.mkdir(parents=True, exist_ok=True)
    git_proc: subprocess.Popen[bytes] | None = None
    extract_proc: subprocess.Popen[bytes] | None = None
    try:
        git_proc = subprocess.Popen(
            ["git", "-C", str(root), "archive", "--format=tar", ref],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        if git_proc.stdout is None:
            return _ExtractOutcome.FAILED
        extract_proc = subprocess.Popen(
            _extractor_argv(dest, MAX_SNAPSHOT_BYTES),
            stdin=git_proc.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        # Close parent's handle so the OS pipe connects git archive directly to the extractor.
        git_proc.stdout.close()

        _, stderr_bytes = extract_proc.communicate(timeout=max(0.0, deadline - time.monotonic()))
        if extract_proc.returncode == EXIT_OVERSIZED:
            log.warning("panel grounding %s@%s exceeds %d bytes; skipped", root.name, ref, MAX_SNAPSHOT_BYTES)
            return _ExtractOutcome.OVERSIZED
        if extract_proc.returncode != EXIT_OK:
            detail = (stderr_bytes or b"").decode("utf-8", errors="replace").strip()
            log.warning("panel grounding %s@%s failed: %s", root.name, ref, detail or extract_proc.returncode)
            return _ExtractOutcome.FAILED

        git_rc = git_proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        if git_rc != 0:
            log.warning("panel grounding git archive for %s@%s exited %d", root.name, ref, git_rc)
            return _ExtractOutcome.FAILED
        return _ExtractOutcome.OK
    except subprocess.TimeoutExpired:
        log.warning("panel grounding snapshot of %s@%s timed out after %.1fs", root.name, ref, ARCHIVE_TIMEOUT_SECONDS)
        return _ExtractOutcome.FAILED
    except OSError as exc:
        log.warning("panel grounding snapshot of %s@%s failed: %s", root.name, ref, exc)
        return _ExtractOutcome.FAILED
    finally:
        _reap_process(extract_proc)
        _reap_process(git_proc)


def _extract_archive(root: Path, ref: str, dest: Path) -> bool:
    """Extract ``ref`` of the checkout at ``root`` into ``dest``. False if missing, oversized, or failed."""
    return _extract_archive_outcome(root, ref, dest) is _ExtractOutcome.OK


def build_snapshot(repos: dict[str, Path]) -> str | None:
    """Snapshot each repo's origin/main (else main) under one new directory; return it, or None if none worked.

    Pre: ``repos`` maps fleet repository names to local checkouts.
    Post: ``<dir>/<repo>/...`` holds tracked files only; repos that could not be snapshotted are absent.
    Oversized refs stop immediately without falling back to subsequent refs in ``GROUNDING_REFS``.
    The caller owns the directory and must pass it to :func:`remove_snapshot`.
    """
    base = Path(tempfile.mkdtemp(prefix=PANEL_SCRATCH_PREFIX))
    built = 0
    for name, root in repos.items():
        for ref in GROUNDING_REFS:
            dest = base / name
            outcome = _extract_archive_outcome(root, ref, dest)
            if outcome is _ExtractOutcome.OK:
                built += 1
                break
            shutil.rmtree(dest, ignore_errors=True)
            if outcome is not _ExtractOutcome.MISSING:
                break
    if built == 0:
        shutil.rmtree(base, ignore_errors=True)
        return None
    return str(base)


def remove_snapshot(path: str | None) -> None:
    """Delete a snapshot directory; never raises."""
    if path:
        shutil.rmtree(path, ignore_errors=True)
