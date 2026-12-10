"""Staff ``gh`` shim choke point for the fleet WIP cap (#5068, Board O5).

A PR becomes active on a non-draft ``gh pr create`` or a ``gh pr ready`` (the Tools#6307 path); both are counted
here. Drafts stay free. Unknown identity or unreadable GitHub refuses; ``GH_BYPASS_WIP_GATE=1`` overrides.

Admission is atomic across concurrent callers on this host (#5093 review): the GitHub count is checked and a
reservation is written while holding a cross-process file lock, so two contenders cannot both take the last
slot (TOCTOU). Reservations expire after ``_RESERVATION_TTL_SECONDS`` and are counted as active until then.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from coordination.drain_directive_gate import classify_pr_create_exemption
from coordination.wip_gate import UNKNOWN, PrRecord, admission, opening_identity
from coordination.wip_gate_report import Runner, gh_stdout, search_prs
from fcntl_compat import fcntl
from staff.gh_drain_gate_guard import inline_repo, parse_pr_create_args

_DRAFT_HINT = "Open it with --draft and leave it unarmed until active WIP drains."
_RESERVATION_TTL_SECONDS = 180.0
_RESERVATION_DIR_ENV = "GH_WIP_GATE_RESERVATION_DIR"


def _strip_global_repo(argv: Sequence[str]) -> tuple[list[str], str | None]:
    """Strip leading global ``-R/--repo`` flags (valid before the ``pr`` subcommand); return ``(rest, repo)``."""
    repo: str | None = None
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("-R", "--repo") and i + 1 < len(argv):
            repo = argv[i + 1]
            i += 2
        elif (inline := inline_repo(tok)) is not None:
            repo = inline
            i += 1
        else:
            break
    return list(argv[i:]), repo


def _is_draft_create(argv: Sequence[str]) -> bool:
    for tok in argv:
        if tok in ("--draft", "-d"):
            return True
        if tok.startswith("--draft=") and tok.split("=", 1)[1].strip().lower() in ("true", "1", "yes"):
            return True
    return False


def _activating_target(argv: Sequence[str]) -> tuple[tuple[str | None, str, list[str]], list[str]] | None:
    """``((repo, title, labels), rest)`` when ``argv`` makes a PR active; ``None`` otherwise."""
    rest, global_repo = _strip_global_repo(argv)
    if len(rest) < 2 or rest[0] != "pr":
        return None
    if rest[1] == "create" and not _is_draft_create(rest):
        repo, title, labels = parse_pr_create_args(rest)
        return ((repo or global_repo), title or "", labels), rest
    if rest[1] == "ready" and "--undo" not in rest:
        flags = {rest[i]: rest[i + 1] for i in range(len(rest) - 1) if rest[i] in ("-R", "--repo")}
        inline = [r for r in map(inline_repo, rest) if r is not None]
        repo = next(iter([*flags.values(), *inline]), None) or global_repo
        return (repo, "", []), rest
    return None


def _reservation_dir(env: Mapping[str, str]) -> Path:
    raw = (env.get(_RESERVATION_DIR_ENV) or os.environ.get(_RESERVATION_DIR_ENV) or "").strip()
    return Path(raw) if raw else Path(tempfile.gettempdir()) / "rd-wip-gate-reservations"


@contextmanager
def _reservation_lock(directory: Path) -> Iterator[None]:
    """Exclusive cross-process lock serialising count-check + reservation write."""
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".wip-gate.lock"
    handle = lock_path.open("a+b")
    try:
        if sys.platform == "win32":  # pragma: no cover - exercised on Windows hosts via threads
            import msvcrt

            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"\0")
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        elif fcntl is not None:  # pragma: no cover - POSIX hosts
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            if sys.platform == "win32":  # pragma: no cover
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:  # pragma: no cover - POSIX hosts
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _live_reservations(directory: Path, *, at: datetime) -> list[PrRecord]:
    """Synthetic active records for unexpired reservations; stale files are pruned (caller holds the lock)."""
    records: list[PrRecord] = []
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            created = datetime.fromisoformat(str(payload["created_at"]))
            repo = str(payload["repo"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if at - created > timedelta(seconds=_RESERVATION_TTL_SECONDS):
            path.unlink(missing_ok=True)
            continue
        records.append(PrRecord(repo=repo, number=0, author="", created_at=created, activated_at=created))
    return records


def _write_reservation(directory: Path, *, repo: str, at: datetime) -> None:
    name = f"{int(at.timestamp())}-{os.getpid()}-{uuid.uuid4().hex}.json"
    payload = {"repo": repo, "created_at": at.isoformat()}
    # "x" = O_EXCL: the write itself is atomic; unique name makes collision impossible in practice.
    with (directory / name).open("x", encoding="utf-8") as fh:
        json.dump(payload, fh)


def check_wip_gate(
    argv: Sequence[str],
    real_gh: str,
    *,
    env: Mapping[str, str],
    run: Runner = subprocess.run,
    now: datetime | None = None,
) -> tuple[bool, str]:
    """Return ``(allowed, error_message)``; only PR-activating commands are counted."""
    found = _activating_target(argv)
    if found is None or (env.get("GH_BYPASS_WIP_GATE") or "").strip() == "1":
        return True, ""
    (repo, title, labels), rest = found
    if rest[1] == "create" and classify_pr_create_exemption(title=title, labels=labels):
        return True, ""
    role = (env.get("STAFF_ROLE") or "").strip()
    identity = opening_identity("", [f"agent:{role}"]) if role else UNKNOWN
    at = now or datetime.now(UTC)
    directory = _reservation_dir(env)
    try:
        with _reservation_lock(directory):
            view = [real_gh, "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]
            resolved_repo = repo or gh_stdout(view, run=run, env=env).strip()
            records = search_prs(f"org:{resolved_repo.split('/', 1)[0]} is:pr is:open", gh=real_gh, run=run, env=env)
            pending = records + _live_reservations(directory, at=at)
            verdict = admission(pending, resolved_repo, identity, at=at)
            if not verdict.allowed:
                return False, (
                    f"ERROR [wip-gate]: Refusing to activate a PR in {resolved_repo} for identity {identity!r}: "
                    f"{verdict.reason} (fleet active {verdict.fleet_active}, repo active {verdict.repo_active}). "
                    f"{_DRAFT_HINT}"
                )
            _write_reservation(directory, repo=resolved_repo, at=at)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return False, f"ERROR [wip-gate]: WIP gate unavailable ({type(exc).__name__}); refusing. {_DRAFT_HINT}"
    return True, ""
