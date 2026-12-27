"""Cleanup survives a ref-operation timeout in the live receipt harness (#5413).

The independent review of #5411 reproduced offline: the fake GitHub runner raised
``subprocess.TimeoutExpired`` on every DELETE of slot 0, the exception escaped
``run_receipt`` through the fail-closed handler's cleanup retry, all four synthetic
refs leaked and no receipt was returned. These tests pin the repaired contract: a
timeout during the ownership read, the delete or the verification read yields a
failed receipt naming the unverified refs, the remaining owned refs are still
checked, a timed-out delete is verified once and never blindly retried, and an
earlier phase failure stays in the receipt. All offline; CI never touches network.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from datetime import UTC, datetime

import pytest
from staff.wip_gate_live_receipt import Receipt, run_receipt, slot_ref

from tests.unit.test_wip_gate_live_receipt_5113 import _fake_contention, _FakeGitHub

pytestmark = pytest.mark.unit

REPO = "D-sorganization/Runner_Dashboard"
RUN = "receipt-test-1"
T0 = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)

Runner = Callable[..., subprocess.CompletedProcess[str]]


def _read_guard(runner: Runner, path: str, *, nth: int | None) -> tuple[Runner, Callable[[], int]]:
    """Wrap ``runner`` so the nth GET (or every one, when ``nth`` is None) of ``path`` times out."""
    state = {"reads": 0}

    def wrapped(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
        if len(cmd) > 2 and cmd[2] == path and method == "GET":
            state["reads"] += 1
            if state["reads"] == nth or nth is None:
                raise subprocess.TimeoutExpired(cmd, 120)
        return runner(cmd, **kw)

    def hits() -> int:
        return state["reads"]

    return wrapped, hits


def _delete_guard(runner: Runner, path: str) -> tuple[Runner, Callable[[], int]]:
    """Wrap ``runner`` so every DELETE of ``path`` times out (the issue's repro shape)."""
    state = {"attempts": 0}

    def wrapped(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
        if len(cmd) > 2 and cmd[2] == path and method == "DELETE":
            state["attempts"] += 1
            raise subprocess.TimeoutExpired(cmd, 120)
        return runner(cmd, **kw)

    def hits() -> int:
        return state["attempts"]

    return wrapped, hits


def _get_path(ref: str) -> str:
    return f"repos/{REPO}/git/ref/{ref.removeprefix('refs/')}"


def _delete_path(ref: str) -> str:
    return f"repos/{REPO}/git/refs/{ref.removeprefix('refs/')}"


def _cleanup_detail(receipt: Receipt, expected: str) -> dict[str, object]:
    events = [e for e in receipt.events if e["phase"] == "cleanup"]
    assert events, f"no cleanup event recorded: {receipt.to_dict()}"
    assert events[-1]["result"] == expected
    detail = events[-1]["detail"]
    assert isinstance(detail, dict)
    return detail


def _gen_refs() -> tuple[str, str]:
    """Generation refs this run creates on the fake: slot-0 at winner commit1, slot-1 at base commit3."""
    return f"{slot_ref(RUN, 0)}-g-commit1", f"{slot_ref(RUN, 1)}-g-commit3"


def _run(server: _FakeGitHub, runner: Runner) -> Receipt:
    return run_receipt(
        repo=REPO,
        run_id=RUN,
        gh="gh",
        env={},
        run=runner,
        contention=_fake_contention(server),
        now=T0,
        enable_live=True,
    )


def test_cleanup_survives_timeout_during_ownership_read() -> None:
    """Slot-1 ownership read times out in cleanup: name it unverified, keep checking the rest.

    Unknown ownership must never be deleted blindly -- the ref may have moved to a newer
    owner exactly while the read was hanging.
    """
    server = _FakeGitHub()
    slot0, slot1 = slot_ref(RUN, 0), slot_ref(RUN, 1)
    gen0, gen1 = _gen_refs()
    # GETs of slot-1: preflight, interval observation, then cleanup's independent ownership read.
    runner, _ = _read_guard(server.runner, _get_path(slot1), nth=3)

    receipt = _run(server, runner)

    assert not receipt.ok
    assert _cleanup_detail(receipt, "unverified_refs")["unverified"] == [slot1]
    assert slot1 not in server.deletes, "cleanup blindly deleted a ref it could not verify"
    assert slot1 in server.refs
    # the remaining owned refs are still processed after the timed-out one
    assert server.refs.keys().isdisjoint({slot0, gen0, gen1})


def test_cleanup_returns_failed_receipt_when_delete_times_out() -> None:
    """Issue repro: every DELETE of slot-0 raises TimeoutExpired.

    run_receipt must return (not raise) a failed receipt naming slot-0, verify its state
    once instead of assuming the delete succeeded, attempt the delete exactly once (no
    blind retry), and still clean the remaining refs.
    """
    server = _FakeGitHub()
    slot0, slot1 = slot_ref(RUN, 0), slot_ref(RUN, 1)
    gen0, gen1 = _gen_refs()
    runner, delete_attempts = _delete_guard(server.runner, _delete_path(slot0))

    receipt = _run(server, runner)

    assert not receipt.ok
    assert _cleanup_detail(receipt, "unverified_refs")["unverified"] == [slot0]
    assert delete_attempts() == 1, "a timed-out delete was blindly retried"
    assert slot0 in server.refs, "cleanup assumed the timed-out delete succeeded"
    assert server.refs.keys().isdisjoint({slot1, gen0, gen1})


def test_cleanup_reports_unverified_when_verification_read_times_out() -> None:
    """Delete lands, verification read times out: the outcome is unverifiable, not ok.

    GETs of slot-0: pre-run check, post-kill verification, cleanup ownership read, then
    cleanup's post-delete verification -- the 4th is the one that hangs.
    """
    server = _FakeGitHub()
    slot0 = slot_ref(RUN, 0)
    runner, _ = _read_guard(server.runner, _get_path(slot0), nth=4)

    receipt = _run(server, runner)

    assert not receipt.ok
    assert _cleanup_detail(receipt, "unverified_refs")["unverified"] == [slot0]
    assert slot0 not in server.refs  # the delete itself landed
    assert slot0 not in server.deletes[1:], "verification gap triggered a repeat delete"


def test_receipt_survives_cleanup_timeout_after_earlier_phase_failure() -> None:
    """Repro path end to end: a phase raises, cleanup retries, its DELETE also times out.

    The base-commit create times out after contention already won slot-0, so the
    fail-closed handler re-enters cleanup; the timeout there must no longer escape
    run_receipt and the original phase failure must stay visible in the receipt.
    """
    server = _FakeGitHub()
    base = server.runner
    slot0 = slot_ref(RUN, 0)
    state = {"commits": 0}

    def runner(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        method = cmd[cmd.index("-X") + 1] if "-X" in cmd else "GET"
        if cmd[2].endswith("/git/commits") and method == "POST":
            state["commits"] += 1
            if state["commits"] == 3:  # 1-2 are the race commits; 3 is the interval base
                raise subprocess.TimeoutExpired(cmd, 120)
        if cmd[2] == _delete_path(slot0) and method == "DELETE":
            raise subprocess.TimeoutExpired(cmd, 120)
        return base(cmd, **kw)

    receipt = _run(server, runner)

    assert not receipt.ok
    assert receipt.error.startswith("TimeoutExpired"), f"phase failure lost: {receipt.error!r}"
    assert _cleanup_detail(receipt, "unverified_refs")["unverified"] == [slot0]
    assert slot0 in server.refs  # unknown state -> retained as evidence, never retried


def test_interval_observes_base_and_vacancy_before_the_competing_create() -> None:
    server = _FakeGitHub()
    base = slot_ref(RUN, 1)
    _, successor = _gen_refs()
    operations: list[str] = []

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        done = server.runner(cmd, **kwargs)
        if f"ref={base}" in cmd:
            operations.append("publish")
        elif cmd[2] == _get_path(base) and done.returncode == 0:
            operations.append("read base")
        elif cmd[2] == _get_path(successor) and done.returncode == 404:
            operations.append("read vacancy")
        elif f"ref={successor}" in cmd:
            operations.append(f"create {done.returncode}")
        return done

    receipt = _run(server, runner)
    assert receipt.ok, receipt.to_dict()
    phases = [event["phase"] for event in receipt.events]
    assert phases.index("interval_read") < phases.index("interval_create")
    assert operations[:5] == ["publish", "read base", "read vacancy", "create 0", "create 422"]
    assert not server.refs


@pytest.mark.parametrize("fault", ["missing", "moved", "occupied", "unreadable"])
def test_interval_refuses_unconfirmed_vacancy_before_generation_writes(fault: str) -> None:
    server = _FakeGitHub()
    base = slot_ref(RUN, 1)
    _, successor = _gen_refs()
    writes: list[str] = []

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        writes.extend(arg for arg in cmd if arg.startswith("ref=") and "-g-" in arg)
        done = server.runner(cmd, **kwargs)
        if f"ref={base}" in cmd:
            if fault == "missing":
                del server.refs[base]
            elif fault == "moved":
                server.refs[base] = "other-owner"
            elif fault == "occupied":
                server.refs[successor] = "other-owner"
        if fault == "unreadable" and cmd[2] == _get_path(successor):
            return subprocess.CompletedProcess(cmd, 1, "", "HTTP 503")
        return done

    receipt = _run(server, runner)
    assert not receipt.ok, receipt.to_dict()
    assert not writes, "the interval never started, so no generation ref should be posted"
    assert not any(event["phase"] == "interval_create" for event in receipt.events)
    retained = {"moved": base, "occupied": successor}.get(fault)
    assert server.refs == ({retained: "other-owner"} if retained else {})
