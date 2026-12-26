"""Live two-worker WIP-gate receipt harness (#5113): contention, kill/reacquire, cleanup.

The mock guard tests in ``test_wip_gate_5068.py`` prove the compare-and-swap contract
against a fake server. The Board reopened #5113 because mocks do not replace a live
contention and kill/reacquire receipt against the real GitHub ref store. These tests
pin the harness contract (fail-closed preconditions, exactly one create winner,
CAS refusal after an interleaving move, CAS reacquire after the winner dies, and
cleanup scoped to the harness's own ref prefix) with an injected fake runner, so CI
never touches the network. The live run itself is opt-in (``WIP_GATE_LIVE_RECEIPT=1``).
"""

from __future__ import annotations

import json
import subprocess
import threading
from datetime import UTC, datetime
from pathlib import Path

import pytest
from staff.wip_gate_live_receipt import (
    REF_PREFIX,
    CreateOutcome,
    LiveReceiptRefused,
    run_receipt,
    slot_ref,
)

pytestmark = pytest.mark.unit

ORG = "D-sorganization"
REPO = f"{ORG}/Runner_Dashboard"
T0 = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


class _FakeGitHub:
    """Minimal authoritative ref store speaking the ``gh api`` shapes the harness uses."""

    def __init__(self) -> None:
        self.refs: dict[str, str] = {}
        self.commits: dict[str, str] = {}
        self.parents: dict[str, str | None] = {}
        self.deletes: list[str] = []
        self.lock = threading.Lock()
        self.counter = 0
        # Optional hooks invoked under the lock just before a ref create is applied / a ref
        # read is served, to interleave a newer host exactly in that window (#5113).
        self.on_create: object = None
        self.on_get: object = None

    def _descends(self, sha: str, ancestor: str) -> bool:
        seen: set[str] = set()
        cur: str | None = sha
        while cur is not None and cur not in seen:
            if cur == ancestor:
                return True
            seen.add(cur)
            cur = self.parents.get(cur)
        return False

    def runner(self, cmd: list[str], **_: object) -> subprocess.CompletedProcess[str]:
        def done(out: str, rc: int = 0, err: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(cmd, rc, out, err)

        if len(cmd) < 3 or cmd[1] != "api":
            return done("", 1, "unexpected")
        path = cmd[2]
        fields: dict[str, str] = {}
        method = "GET"
        for i, tok in enumerate(cmd):
            if tok == "-X" and i + 1 < len(cmd):
                method = cmd[i + 1]
            elif tok in ("-f", "-F") and i + 1 < len(cmd):
                k, _, v = cmd[i + 1].partition("=")
                fields[k] = v
        if path.endswith("/commits/HEAD"):
            return done("headsha\ttreesha\n")
        if path.endswith("/git/commits") and method == "POST":
            with self.lock:
                self.counter += 1
                sha = f"commit{self.counter}"
                self.commits[sha] = fields.get("message", "")
                self.parents[sha] = fields.get("parents[]")
            return done(sha + "\n")
        if "/git/ref/" in path and method == "GET":
            name = "refs/" + path.rsplit("/git/ref/", 1)[-1]
            with self.lock:
                if self.on_get is not None:
                    self.on_get(name)  # type: ignore[operator]
                sha = self.refs.get(name)
            return done("", 404, "HTTP 404") if sha is None else done(sha + "\n")
        if path.endswith("/git/refs") and method == "POST":
            with self.lock:
                ref = fields.get("ref", "")
                if self.on_create is not None:
                    self.on_create(ref)  # type: ignore[operator]
                if ref in self.refs:
                    return done("", 422, "Reference already exists")
                self.refs[ref] = fields.get("sha", "")
            return done(ref + "\n")
        if "/git/refs/" in path and method == "PATCH":
            name = "refs/" + path.rsplit("/git/refs/", 1)[-1]
            new = fields.get("sha", "")
            with self.lock:
                current = self.refs.get(name)
                if current is None:
                    return done("", 404, "HTTP 404")
                if fields.get("force", "false") != "true" and not self._descends(new, current):
                    return done("", 422, "Update is not a fast forward")
                self.refs[name] = new
            return done("")
        if "/git/refs/" in path and method == "DELETE":
            name = "refs/" + path.rsplit("/git/refs/", 1)[-1]
            with self.lock:
                self.deletes.append(name)
                self.refs.pop(name, None)
            return done("")
        return done("", 1, f"unexpected {method} {path}")


def _fake_contention(server: _FakeGitHub, winner: str = "host-a"):
    """Two workers race ``create`` on slot-0; the named worker wins, the other gets 422."""

    def contend(*, repo: str, ref: str, shas: dict[str, str], run, env) -> list[CreateOutcome]:  # type: ignore[no-untyped-def]
        outcomes = []
        for worker in ("host-a", "host-b"):
            cmd = ["gh", "api", f"repos/{repo}/git/refs", "-X", "POST", "-f", f"ref={ref}", "-f", f"sha={shas[worker]}"]
            done = run(cmd, capture_output=True, text=True, env=dict(env))
            outcomes.append(
                CreateOutcome(
                    worker=worker,
                    hostname=worker,
                    pid=100 + len(outcomes),
                    rc=done.returncode,
                    sha=shas[worker] if done.returncode == 0 else "",
                    killed=worker == winner,
                )
            )
        return outcomes

    return contend


def _run(server: _FakeGitHub, **kw: object):  # type: ignore[no-untyped-def]
    return run_receipt(
        repo=REPO,
        run_id="receipt-test-1",
        gh="gh",
        env={},
        run=server.runner,
        contention=_fake_contention(server),
        now=T0,
        enable_live=True,
        **kw,  # type: ignore[arg-type]
    )


def test_receipt_passes_contention_kill_reacquire_and_scoped_cleanup() -> None:
    server = _FakeGitHub()
    bystander = "refs/wip-gate-reservations/slot-0"
    server.refs[bystander] = "bystander-sha"
    receipt = _run(server)
    assert receipt.ok, receipt.to_dict()
    phases = {e["phase"]: e["result"] for e in receipt.events}
    assert phases["contention"] == "one_winner"
    assert phases["kill_winner"] == "winner_terminated"
    assert phases["interval_create"] == "refused_after_interleave"
    assert phases["reacquire"] == "generation_create"
    assert phases["cleanup"] == "own_refs_deleted"
    # Cleanup deletes only this run's refs; the fleet slot namespace is untouched.
    assert set(server.deletes) >= {slot_ref("receipt-test-1", 0), slot_ref("receipt-test-1", 1)}
    assert all(d.startswith(REF_PREFIX) for d in server.deletes)
    assert server.refs == {bystander: "bystander-sha"}
    assert all(ref.startswith(REF_PREFIX) for ref in server.deletes)
    # Payloads carry the expired short-TTL marker: the dead winner's slot is reacquirable.
    winner_msgs = [m for m in server.commits.values() if "receipt-test-1" in m]
    assert winner_msgs
    for msg in winner_msgs:
        payload = json.loads(msg.splitlines()[-1])
        assert datetime.fromisoformat(payload["expires_at"]) <= T0


def test_cleanup_keeps_generation_ref_a_newer_host_created() -> None:
    """Two-host acceptance (#5113): a generation create that loses is not ours to delete.

    Host B owns ``slot-0-g-<killed winner>`` before our reacquire create; the server refuses
    ours (422 already exists). Cleanup must leave B's reservation untouched: deleting a ref
    after merely *attempting* its creation is exactly the check-then-delete window.
    """
    server = _FakeGitHub()
    planted: list[str] = []

    def host_b_takes_over(ref: str) -> None:
        if "slot-0-g-" in ref and ref not in server.refs:
            server.refs[ref] = "newer-owner"
            planted.append(ref)

    server.on_create = host_b_takes_over
    receipt = _run(server)
    assert not receipt.ok
    assert planted, "the newer host never took the generation ref"
    assert server.refs.get(planted[0]) == "newer-owner", (
        f"cleanup removed a newer owner's reservation: {server.deletes}"
    )
    assert planted[0] not in server.deletes


def test_cleanup_keeps_generation_ref_retargeted_in_the_interval() -> None:
    """Interval acceptance (#5113): a ref moved after our create is retained, never deleted.

    Our reacquire create wins, then host B moves that same ref before cleanup reads it.
    Cleanup re-verifies the sha it wrote; the newer owner's commit is left in place.
    """
    server = _FakeGitHub()
    reads = 0

    def host_b_retargets(name: str) -> None:
        nonlocal reads
        if "slot-0-g-" not in name or name not in server.refs:
            return
        reads += 1
        if reads == 2:  # first read verifies our create; cleanup's read is the second
            server.refs[name] = "newer-owner"

    server.on_get = host_b_retargets
    receipt = _run(server)
    assert reads >= 2, "cleanup never re-read the generation ref"
    assert "newer-owner" in server.refs.values(), f"cleanup removed the retargeted reservation: {server.deletes}"
    assert {e["phase"]: e["result"] for e in receipt.events}["cleanup"] == "newer_owner_retained"


def test_abandoned_contention_cleans_the_slot_this_run_created() -> None:
    """A slot-0 create that landed under a lost worker report is still ours to delete.

    ``_process_contention`` synthesises rc -1 / sha "" when a worker's JSON report is
    missing or truncated, so ``passed`` is False even though the ref now points at one of
    this run's commits. Cleanup must delete it against that sha, never report
    ``own_refs_deleted`` while leaking it, and the receipt must stay not-ok.
    """
    server = _FakeGitHub()

    def lost_report(  # type: ignore[no-untyped-def]
        *, repo: str, ref: str, shas: dict[str, str], run, env
    ) -> list[CreateOutcome]:
        run(
            ["gh", "api", f"repos/{repo}/git/refs", "-X", "POST", "-f", f"ref={ref}", "-f", f"sha={shas['host-a']}"],
            capture_output=True,
            text=True,
            env=dict(env),
        )
        return [CreateOutcome(worker=w, hostname="", pid=0, rc=-1, sha="") for w in ("host-a", "host-b")]

    receipt = run_receipt(
        repo=REPO,
        run_id="receipt-test-1",
        gh="gh",
        env={},
        run=server.runner,
        contention=lost_report,
        now=T0,
        enable_live=True,
    )
    slot0 = slot_ref("receipt-test-1", 0)
    assert not receipt.ok
    assert slot0 in server.deletes, f"leaked a slot this run created: {receipt.to_dict()}"
    assert slot0 not in server.refs


def test_receipt_refuses_without_live_enablement_and_writes_nothing() -> None:
    server = _FakeGitHub()
    with pytest.raises(LiveReceiptRefused, match="disabled"):
        run_receipt(repo=REPO, run_id="receipt-test-1", gh="gh", env={}, run=server.runner, now=T0, enable_live=False)
    assert server.refs == {} and server.deletes == []


def test_receipt_refuses_when_run_ref_preexists() -> None:
    server = _FakeGitHub()
    server.refs[slot_ref("receipt-test-1", 0)] = "someone-else"
    with pytest.raises(LiveReceiptRefused, match="pre-exists"):
        _run(server)
    assert server.refs[slot_ref("receipt-test-1", 0)] == "someone-else"
    assert server.deletes == []


@pytest.mark.parametrize("run_id", ["", "UPPER", "has space", "../escape", "x"])
def test_receipt_refuses_invalid_run_id(run_id: str) -> None:
    server = _FakeGitHub()
    with pytest.raises(LiveReceiptRefused, match="run_id"):
        run_receipt(repo=REPO, run_id=run_id, gh="gh", env={}, run=server.runner, now=T0, enable_live=True)
    assert server.refs == {}


def test_receipt_fails_when_contention_has_no_single_winner() -> None:
    server = _FakeGitHub()

    def both_lose(*, repo: str, ref: str, shas: dict[str, str], run, env) -> list[CreateOutcome]:  # type: ignore[no-untyped-def]
        return [CreateOutcome(worker=w, hostname=w, pid=1, rc=422, sha="") for w in ("host-a", "host-b")]

    receipt = run_receipt(
        repo=REPO,
        run_id="receipt-test-1",
        gh="gh",
        env={},
        run=server.runner,
        contention=both_lose,
        now=T0,
        enable_live=True,
    )
    assert not receipt.ok
    assert {e["phase"]: e["result"] for e in receipt.events}["contention"] == "failed"
    assert server.refs == {}


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ("HTTP 422 Reference already exists", True),
        ("gh: Conflict (HTTP 409)", True),
        ("gh: request 14229 timed out", False),
        ("gh: request 409 failed (HTTP 503)", False),
        ("gh: cache already exists (HTTP 403)", False),
        ("HTTP 422 followed by HTTP 502", False),
    ],
)
def test_receipt_requires_explicit_contender_status(detail: str, expected: bool) -> None:
    """A failed worker must have evidence of a ref conflict."""
    server = _FakeGitHub()

    def contend(*, repo: str, ref: str, shas: dict[str, str], run, env) -> list[CreateOutcome]:  # type: ignore[no-untyped-def]
        run(
            ["gh", "api", f"repos/{repo}/git/refs", "-X", "POST", "-f", f"ref={ref}", "-f", f"sha={shas['host-a']}"],
            capture_output=True,
            text=True,
            env=dict(env),
        )
        return [
            CreateOutcome(worker="host-a", hostname="h", pid=1, rc=0, sha=shas["host-a"], killed=True),
            CreateOutcome(worker="host-b", hostname="h", pid=2, rc=1, sha="", detail=detail),
        ]

    receipt = run_receipt(
        repo=REPO,
        run_id="receipt-test-1",
        gh="gh",
        env={},
        run=server.runner,
        contention=contend,
        now=T0,
        enable_live=True,
    )
    assert receipt.ok is expected, receipt.to_dict()
    assert server.refs == {}


@pytest.mark.parametrize("error", ["request 404 timed out", "request 404 (HTTP 503)", "HTTP 404 then HTTP 502"])
def test_unreadable_preflight_stops_before_writes(error: str) -> None:
    class Unreadable(_FakeGitHub):
        def runner(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "/git/ref/" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 1, "", error)
            return super().runner(cmd, **kwargs)

    server = Unreadable()
    with pytest.raises(LiveReceiptRefused, match="cannot read ref"):
        _run(server)
    assert not server.commits and not server.refs and not server.deletes


def test_cleanup_cannot_certify_an_unreadable_deleted_ref() -> None:
    class Unverified(_FakeGitHub):
        def runner(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if self.deletes and cmd[2].endswith("/git/ref/wip-gate-live-receipt/receipt-test-1/slot-0"):
                return subprocess.CompletedProcess(cmd, 1, "", "request 404 failed (HTTP 502)")
            return super().runner(cmd, **kwargs)

    server = Unverified()
    receipt = _run(server)
    assert not receipt.ok
    # #5413 names the ref whose post-delete state stayed unreadable instead of a bare "failed".
    assert receipt.events[-1]["result"] == "unverified_refs"
    assert receipt.events[-1]["detail"]["unverified"] == [slot_ref("receipt-test-1", 0)]
    assert not server.refs  # Other owned refs still receive scoped cleanup.


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ("request 422 failed (HTTP 503)", False),
        ("gh: Not Found (HTTP 404)", False),
        ("gh: Reference already exists (HTTP 422)", True),
    ],
)
def test_interval_requires_explicit_refusal_status(error: str, expected: bool) -> None:
    class Wrapped(_FakeGitHub):
        def runner(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            result = super().runner(cmd, **kwargs)
            if result.returncode == 422 and any("slot-1-g-" in arg for arg in cmd):
                return subprocess.CompletedProcess(cmd, 1, "", error)
            if result.returncode == 404:
                return subprocess.CompletedProcess(cmd, 1, "", "gh: Not Found (HTTP 404)")
            return result

    server = Wrapped()
    assert _run(server).ok is expected
    assert not server.refs


def test_slot_ref_is_scoped_under_receipt_prefix() -> None:
    assert slot_ref("abc-123", 0) == f"{REF_PREFIX}abc-123/slot-0"
    with pytest.raises(LiveReceiptRefused, match="slot"):
        slot_ref("abc-123", -1)


def test_main_refuses_without_env_flag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.wip_gate_live_receipt import main

    monkeypatch.delenv("WIP_GATE_LIVE_RECEIPT", raising=False)
    out = tmp_path / "receipt.json"
    code = main(["--repo", REPO, "--run-id", "receipt-test-1", "--receipt-out", str(out)])
    assert code == 2
    assert not out.exists()


class _LostCreateReply(_FakeGitHub):
    """Apply the create, then lose the reply (#5419).

    The ref store holds a ref the client cannot confirm: exactly the window where ownership
    used to be recorded only on a successful response, so cleanup certified a leak. The first
    matching create is lost; later posts to the same name (the interval's stale CAS probe) run
    normally, and every post is kept so a test can prove nothing is blindly retried.
    """

    def __init__(self, marker: str) -> None:
        super().__init__()
        self.marker = marker
        self.posts: list[tuple[str, str]] = []
        self.lost: list[str] = []

    def runner(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        ref = next((a.partition("=")[2] for a in cmd if a.startswith("ref=")), "")
        sha = next((a.partition("=")[2] for a in cmd if a.startswith("sha=")), "")
        result = super().runner(cmd, **kwargs)
        if ref and self.marker in ref:
            self.posts.append((ref, sha))
            if not self.lost:
                self.lost.append(ref)
                return subprocess.CompletedProcess(cmd, 1, "", "gh: request 5419 timed out")
        return result


def _assert_no_blind_retry(server: _LostCreateReply) -> None:
    assert len(server.posts) == len(set(server.posts)), f"a create was retried with the same payload: {server.posts}"


def test_lost_reply_on_interval_base_create_fails_and_cleans_the_ref() -> None:
    """The slot-1 base create applied but unconfirmed: fail the receipt, still delete the ref."""
    server = _LostCreateReply("/slot-1")
    receipt = _run(server)
    assert not receipt.ok, receipt.to_dict()
    assert server.lost == [slot_ref("receipt-test-1", 1)]
    _assert_no_blind_retry(server)
    assert slot_ref("receipt-test-1", 1) in server.deletes, f"leaked the interval base ref: {receipt.to_dict()}"
    assert slot_ref("receipt-test-1", 1) not in server.refs


def test_lost_reply_on_interleaver_create_never_certifies_the_interval() -> None:
    """A lost interleaver reply must not pass the interval check on the ref's sha alone."""
    server = _LostCreateReply("slot-1-g-")
    receipt = _run(server)
    assert not receipt.ok, receipt.to_dict()
    gen1 = server.lost[0]
    _assert_no_blind_retry(server)
    assert gen1 in server.deletes, f"leaked the interleaver generation ref: {receipt.to_dict()}"
    assert gen1 not in server.refs


def test_lost_reply_on_reacquire_create_fails_and_cleans_the_ref() -> None:
    """The generation reacquire applied but unconfirmed: fail the receipt, still delete it."""
    server = _LostCreateReply("slot-0-g-")
    receipt = _run(server)
    assert not receipt.ok, receipt.to_dict()
    gen0 = server.lost[0]
    _assert_no_blind_retry(server)
    assert gen0 in server.deletes, f"leaked the reacquired generation ref: {receipt.to_dict()}"
    assert gen0 not in server.refs


def test_lost_reply_never_deletes_a_ref_another_host_owns() -> None:
    """Reconciliation is scoped: an unconfirmed create whose ref is another owner's stays."""
    server = _LostCreateReply("slot-0-g-")
    planted: list[str] = []

    def host_b_owns(ref: str) -> None:
        if "slot-0-g-" in ref and ref not in server.refs:
            server.refs[ref] = "newer-owner"
            planted.append(ref)

    server.on_create = host_b_owns
    receipt = _run(server)
    assert not receipt.ok
    assert planted, "the newer host never took the generation ref"
    assert server.refs.get(planted[0]) == "newer-owner", f"deleted another owner's ref: {server.deletes}"
    assert planted[0] not in server.deletes


def test_lost_reply_with_unreadable_ref_names_it_instead_of_certifying() -> None:
    """When the ref cannot be read after a lost reply, the receipt names it: never a success."""

    class _Unreadable(_LostCreateReply):
        def runner(self, cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            if "/git/ref/" in cmd[2] and "slot-0-g-" in cmd[2]:
                return subprocess.CompletedProcess(cmd, 1, "", "gh: request 5419 timed out")
            return super().runner(cmd, **kwargs)

    server = _Unreadable("slot-0-g-")
    receipt = _run(server)
    assert not receipt.ok
    assert receipt.events[-1]["result"] == "unverified_refs", receipt.to_dict()
    assert server.lost[0] in receipt.events[-1]["detail"]["unverified"]
