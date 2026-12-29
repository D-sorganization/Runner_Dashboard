"""Read-only repository grounding for expert panels (#2511).

A panel seat that cites code needs to read it. When a panel names ``repos``, the engine builds one
disposable snapshot of each repository's ``origin/main`` (``git archive``: tracked files only, no
``.git``, no link back to the checkout) and runs every seat with that directory as its working
directory. Seats keep their provider's read-only chat flag and get only read tools, so a snapshot
can neither be written to nor leak credentials from the checkout's git config.
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path

from staff.cli_projects import PANEL_SCRATCH_PREFIX
from staff.panel_archive_worker import MAX_ARCHIVE_MEMBERS, validate_non_negative_int

log = logging.getLogger("dashboard.staff.panel_grounding")

__all__ = ["GROUNDING_DIR", "GROUNDING_REFS", "GROUNDING_TOOLS", "build_snapshot", "remove_snapshot"]

# Per-panel snapshot directory; set by ``run_panel`` so ``default_turn_runner`` keeps its signature.
GROUNDING_DIR: ContextVar[str | None] = ContextVar("panel_grounding_dir", default=None)
GROUNDING_TOOLS: tuple[str, ...] = ("view_file", "search_code", "list_files")  # keys of CHAT_READ_ONLY_TOOLS
_BRANCH_REFS = {"origin/main": "refs/remotes/origin/main", "main": "refs/heads/main"}
GROUNDING_REFS: tuple[str, ...] = tuple(_BRANCH_REFS)
MAX_SNAPSHOT_BYTES = 400 * 1024 * 1024
ARCHIVE_TIMEOUT_SECONDS = 120.0

_COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


def _validate_ref(ref: str) -> str:
    """Expand only the two snapshot branches so Git cannot prefer a same-named tag."""
    if not isinstance(ref, str) or ref not in _BRANCH_REFS:
        raise ValueError(f"invalid git ref: {ref!r}")
    return _BRANCH_REFS[ref]


def _validate_commit_sha(ref: str) -> str:
    """Validate that ``ref`` is a canonical 40- or 64-hex commit SHA (never option-prefixed).

    Pre: ``ref`` is a lowercase 40-char (SHA-1) or 64-char (SHA-256) hex commit SHA.
    Post: returns ``ref`` unchanged, or raises ``ValueError``.
    """
    if not isinstance(ref, str) or ref.startswith("-") or not _COMMIT_SHA_RE.fullmatch(ref):
        raise ValueError(f"expected full hex commit SHA, got {ref!r}")
    return ref


def _remaining_timeout(deadline: float) -> float:
    """Return remaining seconds until ``deadline``, clamped at ``0.0``."""
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
        return 0.0
    return max(0.0, deadline - time.monotonic())


def _snapshot_commit(root: Path, deadline: float | None = None) -> str | None:
    """Pin the first available ref before sizing it. Only a missing ref permits fallback.

    Pre: ``MAX_SNAPSHOT_BYTES`` and ``MAX_ARCHIVE_MEMBERS`` are non-negative integers;
    every ref in ``GROUNDING_REFS`` names a supported snapshot branch.
    Post: returns a validated hex commit SHA whose tracked tree fits within byte and member caps,
    or ``None`` when no ref resolves, limits are exceeded, or ``deadline`` expires.
    """
    max_bytes = validate_non_negative_int(MAX_SNAPSHOT_BYTES, name="MAX_SNAPSHOT_BYTES")
    max_members = validate_non_negative_int(MAX_ARCHIVE_MEMBERS, name="MAX_ARCHIVE_MEMBERS")
    effective_deadline = time.monotonic() + ARCHIVE_TIMEOUT_SECONDS if deadline is None else deadline
    git = ["git", "-C", str(root)]
    for raw_ref in GROUNDING_REFS:
        ref = _validate_ref(raw_ref)
        rem = _remaining_timeout(effective_deadline)
        if rem <= 0:
            log.warning("panel grounding deadline exceeded before rev-parse for %s", root.name)
            return None
        # git rev-parse treats `--` as pathspec separator (breaking --verify); --end-of-options
        # terminates options before the revision argument.
        resolved = subprocess.run(  # noqa: S603
            [*git, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}^{{commit}}"],
            capture_output=True,
            timeout=rem,
            check=False,
        )
        if resolved.returncode == 1:
            continue
        resolved.check_returncode()
        commit = _validate_commit_sha(resolved.stdout.strip().decode("ascii"))
        rem = _remaining_timeout(effective_deadline)
        if rem <= 0:
            log.warning("panel grounding deadline exceeded before ls-tree for %s@%s", root.name, ref)
            return None
        sizes = subprocess.run(  # noqa: S603
            [*git, "ls-tree", "-r", "--format=%(objectsize)", "--", commit],
            capture_output=True,
            timeout=rem,
            check=True,
        )
        entries = sizes.stdout.splitlines()
        if len(entries) > max_members:
            log.warning("panel grounding snapshot of %s@%s exceeds %d members; skipped", root.name, ref, max_members)
            return None
        # Gitlinks have no archived contents and report "-" instead of a size.
        total = sum(int(size) for size in entries if size != b"-")
        if total > max_bytes:
            log.warning("panel grounding snapshot of %s@%s exceeds %d bytes; skipped", root.name, ref, max_bytes)
            return None
        return commit if _remaining_timeout(effective_deadline) > 0 else None
    return None


def _extract_archive(root: Path, ref: str, dest: Path, deadline: float | None = None) -> bool:
    """Pipe git directly into a separate interpreter. Both children must exit successfully.

    Pre: ``ref`` is a valid hex commit SHA; ``MAX_SNAPSHOT_BYTES`` and ``MAX_ARCHIVE_MEMBERS``
    are non-negative integers.
    Post: returns ``True`` only if both ``git archive`` and the isolated worker exit 0 within
    ``deadline``; worker stderr is discarded and ``producer.stdout`` is closed in the parent.
    """
    commit = _validate_commit_sha(ref)
    max_bytes = validate_non_negative_int(MAX_SNAPSHOT_BYTES, name="MAX_SNAPSHOT_BYTES")
    max_members = validate_non_negative_int(MAX_ARCHIVE_MEMBERS, name="MAX_ARCHIVE_MEMBERS")
    effective_deadline = time.monotonic() + ARCHIVE_TIMEOUT_SECONDS if deadline is None else deadline
    if _remaining_timeout(effective_deadline) <= 0:
        log.warning("panel grounding deadline exceeded before archive for %s@%s", root.name, commit)
        return False

    dest.mkdir(parents=True, exist_ok=True)
    worker = Path(__file__).with_name("panel_archive_worker.py")

    with subprocess.Popen(  # noqa: S603
        ["git", "-C", str(root), "archive", "--format=tar", "--", commit],  # noqa: S607
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as producer:
        consumer: subprocess.Popen[bytes] | None = None
        try:
            rem = _remaining_timeout(effective_deadline)
            if rem <= 0:
                log.warning("panel grounding deadline exceeded before extract for %s@%s", root.name, commit)
                return False
            consumer = subprocess.Popen(
                [sys.executable, "-I", "-S", str(worker), str(dest), str(max_bytes), str(max_members)],
                stdin=producer.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            # Release parent's pipe read end so producer receives EPIPE if the worker exits early.
            if producer.stdout is not None:
                producer.stdout.close()
            # Starting the worker can consume the remaining budget.
            rem = _remaining_timeout(effective_deadline)
            if rem <= 0 or consumer.wait(timeout=rem) != 0:
                return False
            rem = _remaining_timeout(effective_deadline)
            if rem <= 0:
                return False
            return producer.wait(timeout=rem) == 0 and _remaining_timeout(effective_deadline) > 0
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("panel grounding snapshot of %s@%s failed: %s", root.name, commit, exc)
            return False
        finally:
            if producer.stdout is not None and not producer.stdout.closed:
                producer.stdout.close()
            if consumer is not None and consumer.poll() is None:
                consumer.kill()
                consumer.wait()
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
        deadline = time.monotonic() + ARCHIVE_TIMEOUT_SECONDS
        try:
            commit = _snapshot_commit(root, deadline=deadline)
            if commit and _extract_archive(root, commit, dest, deadline=deadline):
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
