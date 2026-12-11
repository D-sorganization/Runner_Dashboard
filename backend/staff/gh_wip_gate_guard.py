"""Staff ``gh`` shim choke point for the fleet WIP cap (#5068, Board O5).

A PR becomes active on a non-draft ``gh pr create`` or a ``gh pr ready`` (the Tools#6307 path); both are counted
here. Drafts stay free. Unknown identity or unreadable GitHub refuses; ``GH_BYPASS_WIP_GATE=1`` overrides.

Admission is atomic fleet-wide (#5093 review, issuecomment-7576017014): by default the reservation is a
slot ref created on GitHub itself -- ref creation is atomic server-side, so two hosts competing for the
last slot cannot both win. ``GH_WIP_GATE_RESERVATION_DIR`` selects a local single-host directory instead
(tests/dev only; it cannot enforce the cap across hosts). Reservations expire after
``_RESERVATION_TTL_SECONDS`` and are counted as active until then; an expired slot ref is reclaimed
by a fast-forward ref update (compare-and-swap), never deleted, so a host that took the slot over in
between is never overwritten.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from coordination.drain_directive_gate import classify_pr_create_exemption
from coordination.wip_gate import FLEET_ACTIVE_CAP, UNKNOWN, Admission, PrRecord, admission, opening_identity
from coordination.wip_gate_report import Runner, gh_stdout, search_prs
from fcntl_compat import fcntl
from staff.gh_drain_gate_guard import inline_repo, parse_pr_create_args

_DRAFT_HINT = "Open it with --draft and leave it unarmed until active WIP drains."
_RESERVATION_TTL_SECONDS = 180.0
_RESERVATION_DIR_ENV = "GH_WIP_GATE_RESERVATION_DIR"
_RESERVATION_REPO_ENV = "GH_WIP_GATE_RESERVATION_REPO"
_SLOT_REF_PREFIX = "refs/wip-gate-reservations/slot-"
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    """One lock per reservation path per process: ``flock``/``msvcrt`` alone do not exclude sibling threads."""
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        return _THREAD_LOCKS.setdefault(key, threading.Lock())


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


def _reservation_dir_raw(env: Mapping[str, str]) -> str:
    return (env.get(_RESERVATION_DIR_ENV) or os.environ.get(_RESERVATION_DIR_ENV) or "").strip()


def _reservation_dir(env: Mapping[str, str]) -> Path:
    return Path(_reservation_dir_raw(env))


@contextmanager
def _reservation_lock(directory: Path) -> Iterator[None]:
    """Exclusive lock serialising count-check + reservation write (threads in-process, processes via file)."""
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / ".wip-gate.lock"
    thread_lock = _thread_lock_for(lock_path)
    thread_lock.acquire()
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
            thread_lock.release()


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
        records.append(PrRecord(repo=repo, number=0, author="", created_at=created, activated_at=min(created, at)))
    return records


def _write_reservation(directory: Path, *, repo: str, at: datetime) -> None:
    name = f"{int(at.timestamp())}-{os.getpid()}-{uuid.uuid4().hex}.json"
    payload = {"repo": repo, "created_at": at.isoformat()}
    # "x" = O_EXCL: the write itself is atomic; unique name makes collision impossible in practice.
    with (directory / name).open("x", encoding="utf-8") as fh:
        json.dump(payload, fh)


def _gh_api(
    real_gh: str,
    run: Runner,
    env: Mapping[str, str],
    path: str,
    *,
    method: str | None = None,
    fields: Sequence[str] = (),
    typed_fields: Sequence[str] = (),
    jq: str | None = None,
) -> str:
    cmd = [real_gh, "api", path]
    if method is not None:
        cmd += ["-X", method]
    for field in fields:
        cmd += ["-f", field]
    for field in typed_fields:
        cmd += ["-F", field]
    if jq is not None:
        cmd += ["--jq", jq]
    return gh_stdout(cmd, run=run, env=env)


def _authoritative_repo(env: Mapping[str, str], resolved_repo: str) -> str:
    raw = (env.get(_RESERVATION_REPO_ENV) or os.environ.get(_RESERVATION_REPO_ENV) or "").strip()
    return raw or f"{resolved_repo.split('/', 1)[0]}/Runner_Dashboard"


def _aware(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _github_reservations(
    real_gh: str, run: Runner, env: Mapping[str, str], auth_repo: str, *, at: datetime
) -> tuple[list[tuple[int, PrRecord]], list[tuple[int, str]], set[int]]:
    """Live reservations, expired reservations eligible for takeover, and every occupied slot.

    Expired refs are never deleted. A delete by ref name cannot be made atomic with another
    host re-creating the same slot, so expiry is reclaimed by a fast-forward ref update
    (compare-and-swap) in ``_claim_github_slot``: a ref that moved in between makes the update
    fail instead of removing the newer owner's reservation.
    """
    listed = _gh_api(
        real_gh,
        run,
        env,
        f"repos/{auth_repo}/git/matching-refs/wip-gate-reservations/slot",
        jq=".[] | [.ref, .object.sha] | @tsv",
    )
    live: list[tuple[int, PrRecord]] = []
    expired: list[tuple[int, str]] = []
    occupied: set[int] = set()
    for line in listed.splitlines():
        ref, _, sha = line.partition("\t")
        try:
            slot = int(ref.rsplit("-", 1)[-1])
        except ValueError:
            continue
        occupied.add(slot)
        message = _gh_api(real_gh, run, env, f"repos/{auth_repo}/git/commits/{sha.strip()}", jq=".message")
        payload: dict[str, object] | None = None
        for candidate in reversed(message.splitlines()):
            if candidate.strip().startswith("{"):
                try:
                    parsed = json.loads(candidate)
                except ValueError:
                    continue
                if isinstance(parsed, dict):
                    payload = parsed
                    break
        if payload is None:
            continue
        try:
            created = _aware(payload["created_at"])
            expires = _aware(payload["expires_at"])
            repo = str(payload["repo"])
        except (KeyError, TypeError, ValueError):
            continue
        if expires <= at:
            expired.append((slot, sha.strip()))
            continue
        live.append((slot, PrRecord(repo=repo, number=0, author="", created_at=created, activated_at=min(created, at))))
    return live, expired, occupied


def _is_ref_race(exc: subprocess.SubprocessError) -> bool:
    """True only for a lost server-side ref race (create: 422 already exists; update: 409/422)."""
    if not isinstance(exc, subprocess.CalledProcessError):
        return False
    detail = f"{exc.stderr or ''} {exc.output or ''}".lower()
    return exc.returncode in (409, 422) or "409" in detail or "422" in detail or "already exists" in detail


def _claim_github_slot(
    real_gh: str,
    run: Runner,
    env: Mapping[str, str],
    *,
    auth_repo: str,
    records: list[PrRecord],
    resolved_repo: str,
    identity: str,
    at: datetime,
) -> Admission:
    """Claim a fleet slot by atomic ref creation or a fast-forward takeover; only a confirmed ref write authorizes."""
    verdict = Admission(False, "reservation_unavailable", 0, 0)
    attempted: set[int] = set()
    for _attempt in range(FLEET_ACTIVE_CAP + 1):
        live, expired, occupied = _github_reservations(real_gh, run, env, auth_repo, at=at)
        verdict = admission(records + [record for _slot, record in live], resolved_repo, identity, at=at)
        if not verdict.allowed:
            return verdict
        takeover = next(((slot, sha) for slot, sha in expired if slot not in attempted), None)
        taken = occupied | attempted
        free = None if takeover is not None else next((k for k in range(FLEET_ACTIVE_CAP) if k not in taken), None)
        if takeover is None and free is None:
            return Admission(False, "reservation_unavailable", verdict.fleet_active, verdict.repo_active)
        head_out = _gh_api(real_gh, run, env, f"repos/{auth_repo}/commits/HEAD", jq="[.sha, .commit.tree.sha] | @tsv")
        head, _, tree = head_out.partition("\t")
        payload = {
            "repo": resolved_repo,
            "created_at": at.isoformat(),
            "expires_at": (at + timedelta(seconds=_RESERVATION_TTL_SECONDS)).isoformat(),
            "nonce": uuid.uuid4().hex,
        }
        message = f"wip-gate-reservation\n{json.dumps(payload)}"
        if takeover is not None:
            slot, expected = takeover
            # Parent the new reservation on the expired commit so the fast-forward-only
            # PATCH succeeds only while the ref still points at what we read. A host that took the
            # slot over in between wrote a sibling commit, so our update is refused, never applied.
            # ``force=false`` is sent explicitly (typed, not the server default) so the
            # compare-and-swap contract cannot silently degrade to a forced overwrite (#5113).
            commit = _gh_api(
                real_gh,
                run,
                env,
                f"repos/{auth_repo}/git/commits",
                method="POST",
                fields=[f"message={message}", f"tree={tree.strip()}", f"parents[]={expected}"],
                jq=".sha",
            ).strip()
            try:
                _gh_api(
                    real_gh,
                    run,
                    env,
                    f"repos/{auth_repo}/git/refs/wip-gate-reservations/slot-{slot}",
                    method="PATCH",
                    fields=[f"sha={commit}"],
                    typed_fields=["force=false"],
                )
            except subprocess.SubprocessError:
                # Not provably reclaimable: leave the ref untouched, never re-target it, and let the
                # next listing decide (a free slot may still be usable).
                attempted.add(slot)
                continue
            return verdict
        if free is None:  # unreachable: a takeover or a free slot was selected above
            return Admission(False, "reservation_unavailable", verdict.fleet_active, verdict.repo_active)
        commit = _gh_api(
            real_gh,
            run,
            env,
            f"repos/{auth_repo}/git/commits",
            method="POST",
            fields=[f"message={message}", f"tree={tree.strip()}", f"parents[]={head.strip()}"],
            jq=".sha",
        ).strip()
        try:
            _gh_api(
                real_gh,
                run,
                env,
                f"repos/{auth_repo}/git/refs",
                method="POST",
                fields=[f"ref={_SLOT_REF_PREFIX}{free}", f"sha={commit}"],
            )
        except subprocess.SubprocessError as exc:
            if not _is_ref_race(exc):
                return Admission(False, "reservation_unavailable", verdict.fleet_active, verdict.repo_active)
            attempted.add(free)  # another host won this slot; never re-target it, loop re-counts
            continue
        return verdict
    return Admission(False, "reservation_unavailable", verdict.fleet_active, verdict.repo_active)


def _refusal(resolved_repo: str, identity: str, verdict: Admission) -> str:
    return (
        f"ERROR [wip-gate]: Refusing to activate a PR in {resolved_repo} for identity {identity!r}: "
        f"{verdict.reason} (fleet active {verdict.fleet_active}, repo active {verdict.repo_active}). {_DRAFT_HINT}"
    )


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
    try:
        view = [real_gh, "repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"]
        resolved_repo = repo or gh_stdout(view, run=run, env=env).strip()
        records = search_prs(f"org:{resolved_repo.split('/', 1)[0]} is:pr is:open", gh=real_gh, run=run, env=env)
        if _reservation_dir_raw(env):
            directory = _reservation_dir(env)
            with _reservation_lock(directory):
                verdict = admission(records + _live_reservations(directory, at=at), resolved_repo, identity, at=at)
                if not verdict.allowed:
                    return False, _refusal(resolved_repo, identity, verdict)
                _write_reservation(directory, repo=resolved_repo, at=at)
        else:
            verdict = _claim_github_slot(
                real_gh,
                run,
                env,
                auth_repo=_authoritative_repo(env, resolved_repo),
                records=records,
                resolved_repo=resolved_repo,
                identity=identity,
                at=at,
            )
            if not verdict.allowed:
                return False, _refusal(resolved_repo, identity, verdict)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        return False, f"ERROR [wip-gate]: WIP gate unavailable ({type(exc).__name__}); refusing. {_DRAFT_HINT}"
    return True, ""
