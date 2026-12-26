"""A ref create can land even when the receipt harness never sees success (#5419)."""

from __future__ import annotations

import subprocess
from typing import Never

import pytest
from staff.wip_gate_live_receipt import run_receipt, slot_ref

from tests.unit.test_wip_gate_live_receipt_5113 import _FakeGitHub
from tests.unit.test_wip_gate_live_receipt_5413 import REPO, RUN, _cleanup_detail, _gen_refs, _get_path, _run

pytestmark = pytest.mark.unit

BASE = slot_ref(RUN, 1)
REACQUIRE, INTERLEAVE = _gen_refs()


@pytest.mark.parametrize("ref", [BASE, INTERLEAVE, REACQUIRE])
@pytest.mark.parametrize("failure", ["timeout", "gateway"])
def test_lost_create_reply_fails_and_cleans_without_retry(ref: str, failure: str) -> None:
    server = _FakeGitHub()
    attempts = 0

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        nonlocal attempts
        result = server.runner(cmd, **kwargs)
        if f"ref={ref}" in cmd:
            attempts += 1
            if result.returncode == 0:
                if failure == "timeout":
                    raise subprocess.TimeoutExpired(cmd, 120)
                return subprocess.CompletedProcess(cmd, 1, "", "Bad Gateway (HTTP 502)")
        return result

    receipt = _run(server, runner)
    assert not receipt.ok, receipt.to_dict()
    assert not server.refs
    assert attempts == 1
    assert server.deletes.count(ref) == 1


@pytest.mark.parametrize("state", ["other_owner", "unreadable", "absent"])
def test_ambiguous_create_never_authorizes_a_blind_delete(state: str) -> None:
    server = _FakeGitHub()

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if f"ref={REACQUIRE}" in cmd:
            if state == "other_owner":
                server.refs[REACQUIRE] = "another-owner"
            raise subprocess.TimeoutExpired(cmd, 120)
        if state == "unreadable" and cmd[2] == _get_path(REACQUIRE):
            raise OSError("read unavailable")
        return server.runner(cmd, **kwargs)

    receipt = _run(server, runner)
    assert not receipt.ok
    assert REACQUIRE not in server.deletes
    assert server.refs == ({REACQUIRE: "another-owner"} if state == "other_owner" else {})
    expected = {"other_owner": "newer_owner_retained", "unreadable": "unverified_refs", "absent": "own_refs_deleted"}
    detail = _cleanup_detail(receipt, expected[state])
    assert detail["unverified"] == ([REACQUIRE] if state == "unreadable" else [])
    assert detail["retained"] == ([REACQUIRE] if state == "other_owner" else [])


def test_lost_reply_when_stale_create_unexpectedly_wins() -> None:
    """The interleaver disappeared before the stale create. Both commits belong to this run."""
    server = _FakeGitHub()

    def runner(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if f"ref={INTERLEAVE}" in cmd and INTERLEAVE in server.refs:
            del server.refs[INTERLEAVE]
            assert server.runner(cmd, **kwargs).returncode == 0
            raise subprocess.TimeoutExpired(cmd, 120)
        return server.runner(cmd, **kwargs)

    receipt = _run(server, runner)
    assert not receipt.ok
    assert not server.refs
    assert server.deletes.count(INTERLEAVE) == 1


def test_worker_transport_raises_after_slot_creation() -> None:
    server = _FakeGitHub()
    slot = slot_ref(RUN, 0)

    def interrupted(*, ref: str, shas: dict[str, str], **_kwargs: object) -> Never:
        server.refs[ref] = shas["host-b"]
        raise OSError("worker report lost")

    receipt = run_receipt(repo=REPO, run_id=RUN, run=server.runner, contention=interrupted, enable_live=True)
    assert not receipt.ok
    assert "worker report lost" in receipt.error
    assert not server.refs
    assert server.deletes == [slot]
