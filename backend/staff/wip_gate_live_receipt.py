"""Live two-worker receipt for the fleet WIP-gate atomicity contract (#5113).

Mock tests prove the compare-and-swap contract against a fake GitHub server; they do
not replace a live contention receipt. This harness exercises the same GitHub ref
primitives the guard relies on (atomic ref create, fast-forward CAS update with an
explicit ``force=false``, ref delete) against the real ref store, in a namespace
scoped to one run (``refs/wip-gate-live-receipt/<run-id>/``) that never touches the
fleet reservation slots. Takeover uses deterministic generation refs because a live
probe on 2026-12-11 proved GitHub's REST ref update accepts non-fast-forward writes
even with ``force=false`` -- an in-place PATCH is not a compare-and-swap:

1. contention -- two worker processes race to create the same slot ref; exactly one
   may win, the loser must be refused server-side (422 already exists);
2. kill/reacquire -- the winning worker is terminated while holding the ref; the ref
   survives it, and a reacquirer reclaims the slot by creating its generation ref;
3. interval -- an interleaver creates the generation ref between our read and our
   create; the stale create must be refused instead of overwriting its commit;
4. cleanup -- only refs this run created are deleted, each re-verified as still ours, and
   deletion is verified; a ref a newer host owns is retained, never removed, and a ref whose
   state a transport timeout leaves unverifiable is named in the failed receipt, not retried.

Fail-closed by design: without ``WIP_GATE_LIVE_RECEIPT=1`` the CLI refuses to run and
writes nothing; a pre-existing run ref aborts before any write; any unexpected error
still attempts scoped cleanup and reports ``ok=false``. Enforcement stays advisory:
this harness neither wires the gate into the installed wrapper nor enables it.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from head_sha import FULL_SHA_CHARS, is_canonical_head_sha
from staff.gh_wip_gate_guard import generation_ref  # noqa: E402

logger = logging.getLogger(__name__)

REF_PREFIX = "refs/wip-gate-live-receipt/"
LIVE_ENV = "WIP_GATE_LIVE_RECEIPT"
_WORKERS = ("host-a", "host-b")
_RUN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,63}$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TIMEOUT = 120
_HTTP_MARKER = re.compile(r"\bHTTP[ \t]+([1-5][0-9]{2})\b")


class LiveReceiptRefused(RuntimeError):
    """Precondition refusal raised before any live write."""


class _Unknown:
    """Sentinel type: the transport could not report this ref's state (#5413)."""


_UNKNOWN = _Unknown()
# Transport failures cleanup must tolerate without aborting the whole pass (#5413):
# subprocess.TimeoutExpired is a SubprocessError; gh.exe launch failures are OSError.
_TRANSPORT_ERRORS = (subprocess.SubprocessError, OSError, LiveReceiptRefused)


@dataclass(frozen=True)
class CreateOutcome:
    """One worker's ref-create attempt, as reported back to the parent."""

    worker: str
    hostname: str
    pid: int
    rc: int
    sha: str
    killed: bool = False
    detail: str = ""


# A contention callable races two workers to create ``ref`` from ``shas`` and reports
# both outcomes. The default implementation spawns real worker processes; tests inject
# a fake backed by an in-process ref store.
Contention = Callable[..., list[CreateOutcome]]
Runner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass
class Receipt:
    """Ordered phase events plus the verdict; ``ok`` is true only if every phase passed."""

    repo: str
    run_id: str
    started_at: str
    ok: bool = False
    error: str = ""
    events: list[dict[str, object]] = field(default_factory=list)

    def event(self, phase: str, result: str, **detail: object) -> None:
        self.events.append({"phase": phase, "result": result, "at": datetime.now(UTC).isoformat(), "detail": detail})

    def to_dict(self) -> dict[str, object]:
        return {
            "repo": self.repo,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "ok": self.ok,
            "error": self.error,
            "enforcement": "advisory",
            "events": self.events,
        }


def slot_ref(run_id: str, slot: int) -> str:
    """Ref for one harness slot, scoped under ``REF_PREFIX``; invalid inputs refuse."""
    if not _RUN_ID_RE.fullmatch(run_id or ""):
        raise LiveReceiptRefused(f"invalid run_id {run_id!r}")
    if not isinstance(slot, int) or isinstance(slot, bool) or slot < 0:
        raise LiveReceiptRefused(f"invalid slot {slot!r}")
    return f"{REF_PREFIX}{run_id}/slot-{slot}"


def _validate_repo(repo: str) -> None:
    if not _REPO_RE.fullmatch(repo or "") or any(part in {".", ".."} for part in repo.split("/")):
        raise LiveReceiptRefused(f"invalid repo {repo!r}")


def _api(
    gh: str,
    run: Runner,
    env: Mapping[str, str],
    repo: str,
    path: str,
    *,
    method: str,
    fields: list[str] | None = None,
    typed: list[str] | None = None,
    jq: str | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [gh, "api", f"repos/{repo}/{path}", "-X", method]
    for f in fields or []:
        cmd += ["-f", f]
    for f in typed or []:
        cmd += ["-F", f]
    if jq is not None:
        cmd += ["--jq", jq]
    return run(cmd, capture_output=True, text=True, timeout=_TIMEOUT, env=dict(env) if env else None)


def _ref_sha(gh: str, run: Runner, env: Mapping[str, str], repo: str, ref: str) -> str | None:
    """Current sha for ``ref``; ``None`` on 404; any other failure refuses (fail closed)."""
    short = ref.removeprefix("refs/")
    done = _api(gh, run, env, repo, f"git/ref/{short}", method="GET", jq=".object.sha")
    if _http_status(done.returncode, done.stderr) == 404:
        return None
    if done.returncode != 0:
        raise LiveReceiptRefused(f"cannot read ref {ref} (rc={done.returncode})")
    return done.stdout.strip()


def _head(gh: str, run: Runner, env: Mapping[str, str], repo: str) -> tuple[str, str]:
    done = _api(gh, run, env, repo, "commits/HEAD", method="GET", jq="[.sha, .commit.tree.sha] | @tsv")
    if done.returncode != 0:
        raise LiveReceiptRefused(f"cannot read HEAD of {repo} (rc={done.returncode})")
    head, _, tree = done.stdout.strip().partition("\t")
    if not head.strip() or not tree.strip():
        raise LiveReceiptRefused(f"cannot parse HEAD of {repo}")
    return head.strip(), tree.strip()


def _message(*, repo: str, run_id: str, worker: str, at: datetime) -> str:
    # ``expires_at`` is already past: the holder is modelled as dead/expired, which is
    # exactly the state a reacquirer must reclaim by CAS after the kill.
    payload = {
        "repo": repo,
        "run_id": run_id,
        "worker": worker,
        "created_at": at.isoformat(),
        "expires_at": (at - timedelta(seconds=1)).isoformat(),
        "nonce": uuid.uuid4().hex,
    }
    return f"wip-gate-live-receipt\n{json.dumps(payload)}"


def _commit(
    gh: str,
    run: Runner,
    env: Mapping[str, str],
    repo: str,
    *,
    message: str,
    tree: str,
    parent: str,
) -> str:
    done = _api(
        gh,
        run,
        env,
        repo,
        "git/commits",
        method="POST",
        jq=".sha",
        fields=[f"message={message}", f"tree={tree}", f"parents[]={parent}"],
    )
    if done.returncode != 0:
        raise LiveReceiptRefused(f"commit create refused (rc={done.returncode})")
    return done.stdout.strip()


def _http_status(rc: int, detail: str | None) -> int:
    """Use a direct status or one unambiguous HTTP marker, never a bare request ID."""
    if rc == 0:
        return 0
    statuses = {int(code) for code in _HTTP_MARKER.findall(detail or "")}
    if 400 <= rc < 600:
        statuses.add(rc)
    if len(statuses) > 1:
        return -1
    return next(iter(statuses), rc)


def _is_ref_race(outcome: CreateOutcome) -> bool:
    """Require an explicit conflict status from the losing create."""
    return _http_status(outcome.rc, outcome.detail) in (409, 422)


def _wait_for(path: Path, *, timeout: float = 120.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return True
        time.sleep(0.05)
    return False


def _worker_create(args: argparse.Namespace) -> int:
    """Worker mode: wait at the barrier, create the ref once, report, then hold if winner."""
    _validate_repo(args.repo)
    if args.worker not in _WORKERS or args.ref != slot_ref(args.run_id, 0):
        raise LiveReceiptRefused("worker must target this run's contention slot")
    if not is_canonical_head_sha(args.sha, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS):
        raise LiveReceiptRefused("worker requires a full commit SHA")
    if not all((args.barrier, args.release, args.out)):
        raise LiveReceiptRefused("worker requires barrier, release and outcome paths")
    if not _wait_for(Path(args.barrier)):
        return 3
    env = dict(os.environ)
    done = _api(
        args.gh,
        subprocess.run,
        env,
        args.repo,
        "git/refs",
        method="POST",
        fields=[f"ref={args.ref}", f"sha={args.sha}"],
    )
    detail = (done.stderr or "").strip()
    if len(detail) > 200:
        # Truncation can hide a conflict or a second, contradictory status.
        codes = sorted(set(_HTTP_MARKER.findall(detail)))
        detail = " ".join(f"HTTP {code}" for code in codes[:2])
    outcome = {
        "worker": args.worker,
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "rc": done.returncode,
        "sha": args.sha if done.returncode == 0 else "",
        "detail": detail,
    }
    Path(args.out).write_text(json.dumps(outcome), encoding="utf-8")
    if done.returncode == 0:  # winner holds (so the parent can kill it) until released
        _wait_for(Path(args.release), timeout=300.0)
    return 0


def _process_contention(
    *, repo: str, run_id: str, ref: str, shas: dict[str, str], run: Runner, env: Mapping[str, str], gh: str = "gh"
) -> list[CreateOutcome]:  # noqa: ARG001
    """Race two real worker processes; kill the winner once its create has landed."""
    import tempfile

    backend = str(Path(__file__).resolve().parents[1])
    child_env = {**os.environ, **dict(env), "PYTHONPATH": backend}
    outcomes: list[CreateOutcome] = []
    with tempfile.TemporaryDirectory(prefix="wip-live-receipt-") as td:
        root = Path(td)
        barrier, release = root / "go", root / "release"
        procs: dict[str, subprocess.Popen[bytes]] = {}
        for worker in _WORKERS:
            cmd = [
                sys.executable,
                "-m",
                "staff.wip_gate_live_receipt",
                "--worker-create",
                "--run-id",
                run_id,
                "--gh",
                gh,
                "--repo",
                repo,
                "--ref",
                ref,
                "--sha",
                shas[worker],
                "--worker",
                worker,
                "--barrier",
                str(barrier),
                "--release",
                str(release),
                "--out",
                str(root / f"{worker}.json"),
            ]
            procs[worker] = subprocess.Popen(cmd, env=child_env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        barrier.touch()
        for worker in _WORKERS:
            out_path = root / f"{worker}.json"
            _wait_for(out_path)
            try:
                data = json.loads(out_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                data = {"worker": worker, "hostname": "", "pid": 0, "rc": -1, "sha": ""}
            outcomes.append(
                CreateOutcome(
                    worker=worker,
                    hostname=str(data.get("hostname", "")),
                    pid=int(data.get("pid") or 0),
                    rc=int(data.get("rc", -1)),
                    sha=str(data.get("sha", "")),
                    detail=str(data.get("detail", "")),
                )
            )
        killed: set[str] = set()
        for outcome in outcomes:
            proc = procs[outcome.worker]
            if outcome.rc == 0 and proc.poll() is None:
                proc.terminate()
                killed.add(outcome.worker)
        release.touch()
        for proc in procs.values():
            try:
                proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
        return [CreateOutcome(**{**o.__dict__, "killed": o.worker in killed}) for o in outcomes]


def _cleanup(
    gh: str, run: Runner, env: Mapping[str, str], repo: str, receipt: Receipt, owned: Mapping[str, str]
) -> bool:
    """Delete only refs this run created, and only while they still point at this run's commit.

    GitHub's ref DELETE has no expected-sha precondition, so a read and a delete can never be one
    atomic request. The window is instead unreachable through the reservation protocol: a newer
    owner takes over by creating a *new* generation ref, never by re-targeting an existing one
    (the guard never PATCHes or DELETEs reservation refs), so a name this run created is never
    re-owned while it exists. Ownership is recorded only after our create succeeded and is
    re-verified before each delete, so a ref a newer host owns -- because our create lost, or
    because the ref moved in the interval -- is retained, never removed.

    A transport failure on any single ref operation (#5413) never aborts the pass: the ref is
    reported unverified and the remaining owned refs are still checked. A timed-out or failed
    delete is resolved by one verification read -- never assumed gone, never blindly retried --
    because a second DELETE could act on a state the first request already changed.
    """
    retained: list[str] = []
    unverified: list[str] = []
    for ref, sha in owned.items():
        current = _probe(gh, run, env, repo, ref)
        if current is _UNKNOWN:
            unverified.append(ref)  # ownership unknown: a blind DELETE could hit a newer owner's ref
            continue
        if current is None:
            continue
        if current != sha:
            retained.append(ref)
            continue
        done: subprocess.CompletedProcess[str] | None = None
        try:
            done = _api(gh, run, env, repo, f"git/refs/{ref.removeprefix('refs/')}", method="DELETE")
        except _TRANSPORT_ERRORS:
            pass
        if done is None or done.returncode != 0:
            after = _probe(gh, run, env, repo, ref)
            if after is None:
                continue  # the delete landed despite the error -- verified, not assumed
            if isinstance(after, str) and after != sha:
                retained.append(ref)  # moved to a different owner while our request hung
            else:
                unverified.append(ref)  # still ours, or unreadable: no blind retry
            continue
        if _probe(gh, run, env, repo, ref) is not None:  # still present, or verification hung
            unverified.append(ref)
    if unverified:
        result = "unverified_refs"
    elif retained:
        result = "newer_owner_retained"
    else:
        result = "own_refs_deleted"
    receipt.event("cleanup", result, refs=sorted(owned), retained=retained, unverified=unverified)
    return not unverified and not retained


def _probe(gh: str, run: Runner, env: Mapping[str, str], repo: str, ref: str) -> str | None | _Unknown:
    """``_ref_sha`` made transport-failure tolerant: sha, ``None`` (gone) or ``_UNKNOWN`` (#5413)."""
    try:
        return _ref_sha(gh, run, env, repo, ref)
    except _TRANSPORT_ERRORS:
        return _UNKNOWN


def _reconcile_create(
    gh: str,
    run: Runner,
    env: Mapping[str, str],
    repo: str,
    ref: str,
    sha: str,
    done: subprocess.CompletedProcess[str],
    owned: dict[str, str],
) -> bool:
    """Record a create from the ref store; True only when the reply itself succeeded.

    A create the server applied but the client could not confirm is never retried: one read
    decides ownership, so cleanup can still delete a ref this run wrote, retain a newer
    owner's ref, or name an unreadable one instead of certifying a leak (#5419).
    """
    if done.returncode == 0:
        owned[ref] = sha
        return True
    current = _probe(gh, run, env, repo, ref)
    if current is _UNKNOWN:
        owned[ref] = sha  # unreadable: cleanup names it rather than assuming it is gone
    elif current == sha:
        owned[ref] = sha  # the server applied our create; only the reply was lost
    return False


def run_receipt(
    *,
    repo: str,
    run_id: str,
    gh: str = "gh",
    env: Mapping[str, str] | None = None,
    run: Runner = subprocess.run,
    contention: Contention | None = None,
    now: datetime | None = None,
    enable_live: bool = False,
) -> Receipt:
    """Run contention, kill/reacquire, interval-CAS, and scoped cleanup; fail closed."""
    if not enable_live:
        raise LiveReceiptRefused(f"live receipt disabled: set {LIVE_ENV}=1 to run it")
    _validate_repo(repo)
    ref0, ref1 = slot_ref(run_id, 0), slot_ref(run_id, 1)  # validates run_id
    at = now or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    call_env: Mapping[str, str] = env if env is not None else os.environ
    for ref in (ref0, ref1):
        if _ref_sha(gh, run, call_env, repo, ref) is not None:
            raise LiveReceiptRefused(f"run ref {ref} pre-exists; refusing to touch it")
    receipt = Receipt(repo=repo, run_id=run_id, started_at=at.isoformat())
    owned_refs: dict[str, str] = {}
    race: Contention = contention or (lambda **kw: _process_contention(gh=gh, run_id=run_id, **kw))
    try:
        receipt.ok = _run_phases(gh, run, call_env, repo, run_id, at, race, receipt, owned_refs)
    except Exception as exc:  # fail closed: report, attempt scoped cleanup, never raise mid-run
        receipt.error = f"{type(exc).__name__}: {exc}"
        receipt.event("error", "failed", error=receipt.error)
        try:
            _cleanup(gh, run, call_env, repo, receipt, owned_refs)
        except Exception as cleanup_exc:  # a receipt is always returned (#5413); every owned ref stays suspect
            receipt.event(
                "cleanup",
                "unverified_refs",
                refs=sorted(owned_refs),
                retained=[],
                unverified=sorted(owned_refs),
                error=f"{type(cleanup_exc).__name__}: {cleanup_exc}",
            )
        receipt.ok = False
    return receipt


def _run_phases(gh, run, env, repo, run_id, at, race, receipt, owned) -> bool:  # type: ignore[no-untyped-def]
    ref0, ref1 = slot_ref(run_id, 0), slot_ref(run_id, 1)
    head, tree = _head(gh, run, env, repo)
    shas = {
        w: _commit(
            gh, run, env, repo, message=_message(repo=repo, run_id=run_id, worker=w, at=at), tree=tree, parent=head
        )
        for w in _WORKERS
    }
    outcomes = race(repo=repo, ref=ref0, shas=shas, run=run, env=env)
    winners = [o for o in outcomes if o.rc == 0]
    losers = [o for o in outcomes if o.rc != 0]
    passed = (
        len(winners) == 1 and len(losers) == 1 and _is_ref_race(losers[0]) and winners[0].sha == shas[winners[0].worker]
    )
    receipt.event("contention", "one_winner" if passed else "failed", outcomes=[o.__dict__ for o in outcomes])
    if not passed:
        # A worker's create can land while its report is lost (rc -1, sha ""), so ``owned`` is
        # still empty here. The ref is ours only when it points at a sha this run wrote;
        # record that evidence so cleanup deletes it instead of reporting success over a leak.
        current = _ref_sha(gh, run, env, repo, ref0)
        if current in shas.values():
            owned[ref0] = current
        _cleanup(gh, run, env, repo, receipt, owned)
        return False
    winner = winners[0]
    owned[ref0] = winner.sha  # recorded only now: the winner's create is what made it ours
    receipt.event(
        "kill_winner",
        "winner_terminated" if winner.killed else "failed",
        worker=winner.worker,
        pid=winner.pid,
        hostname=winner.hostname,
    )
    passed = passed and winner.killed and _ref_sha(gh, run, env, repo, ref0) == winner.sha
    # Interval: on slot-1, an interleaver creates the generation ref for the expired
    # base after our read; our stale create of the same generation must be refused.
    base = _commit(
        gh, run, env, repo, message=_message(repo=repo, run_id=run_id, worker="host-a", at=at), tree=tree, parent=head
    )
    created = _api(gh, run, env, repo, "git/refs", method="POST", fields=[f"ref={ref1}", f"sha={base}"])
    created_ok = _reconcile_create(gh, run, env, repo, ref1, base, created, owned)
    gen1 = generation_ref(ref1, base)
    interleaver = _commit(
        gh, run, env, repo, message=_message(repo=repo, run_id=run_id, worker="host-b", at=at), tree=tree, parent=base
    )
    interleaved = _api(gh, run, env, repo, "git/refs", method="POST", fields=[f"ref={gen1}", f"sha={interleaver}"])
    interleaved_ok = _reconcile_create(gh, run, env, repo, gen1, interleaver, interleaved, owned)
    stale = _commit(
        gh,
        run,
        env,
        repo,
        message=_message(repo=repo, run_id=run_id, worker="reacquirer", at=at),
        tree=tree,
        parent=base,
    )
    refused = _api(gh, run, env, repo, "git/refs", method="POST", fields=[f"ref={gen1}", f"sha={stale}"])
    status = _http_status(refused.returncode, refused.stderr)
    interval_ok = created_ok and interleaved_ok and status == 422 and _ref_sha(gh, run, env, repo, gen1) == interleaver
    receipt.event("interval_create", "refused_after_interleave" if interval_ok else "failed", rc=status)
    passed = passed and interval_ok
    # Reacquire: create the dead winner's slot-0 generation ref, parented on its commit.
    gen0 = generation_ref(ref0, winner.sha)
    reacquire = _commit(
        gh,
        run,
        env,
        repo,
        message=_message(repo=repo, run_id=run_id, worker="reacquirer", at=at),
        tree=tree,
        parent=winner.sha,
    )
    took = _api(gh, run, env, repo, "git/refs", method="POST", fields=[f"ref={gen0}", f"sha={reacquire}"])
    took_ok = _reconcile_create(gh, run, env, repo, gen0, reacquire, took, owned)
    reacquire_ok = took_ok and _ref_sha(gh, run, env, repo, gen0) == reacquire
    receipt.event("reacquire", "generation_create" if reacquire_ok else "failed", rc=took.returncode)
    passed = passed and reacquire_ok
    passed = _cleanup(gh, run, env, repo, receipt, owned) and passed
    return passed


def main(argv: list[str] | None = None) -> int:
    """CLI: refuse (exit 2) unless ``WIP_GATE_LIVE_RECEIPT=1``; write the JSON receipt."""
    parser = argparse.ArgumentParser(description="Live WIP-gate two-worker receipt (#5113)")
    parser.add_argument("--repo", default="D-sorganization/Runner_Dashboard")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--gh", default="gh")
    parser.add_argument("--receipt-out", default="")
    parser.add_argument("--worker-create", action="store_true")
    parser.add_argument("--worker", default="")
    parser.add_argument("--ref", default="")
    parser.add_argument("--sha", default="")
    parser.add_argument("--barrier", default="")
    parser.add_argument("--release", default="")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)
    if os.environ.get(LIVE_ENV, "").strip() != "1":
        logger.error("refusing: live receipt disabled (set %s=1)", LIVE_ENV)
        return 2
    try:
        if args.worker_create:
            return _worker_create(args)
        run_id = args.run_id or f"receipt-{datetime.now(UTC):%Y%m%d}-{uuid.uuid4().hex[:8]}"
        receipt = run_receipt(repo=args.repo, run_id=run_id, gh=args.gh, enable_live=True)
    except LiveReceiptRefused as exc:
        logger.error("refusing: %s", exc)
        return 2
    body = json.dumps(receipt.to_dict(), indent=2, sort_keys=True)
    if args.receipt_out:
        Path(args.receipt_out).write_text(body + "\n", encoding="utf-8")
    sys.stdout.write(body + "\n")
    return 0 if receipt.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
