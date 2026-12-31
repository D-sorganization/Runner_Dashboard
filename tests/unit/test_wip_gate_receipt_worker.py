"""Offline checks for the CLI boundary of the live receipt workers (#5395)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import IO, Any
from unittest.mock import Mock

import pytest

from staff import wip_gate_live_receipt as receipt

pytestmark = pytest.mark.unit

_REPO = "example/project"
_RUN = "receipt-test-1"
_SHA = "a" * 40
_SHAS = {"host-a": _SHA, "host-b": "b" * 40}
_TERMINATED = 1 if sys.platform == "win32" else -signal.SIGTERM


def _worker_args(worker_dir: Path, override: dict[str, str] | None = None) -> list[str]:
    options = {
        "--run-id": _RUN,
        "--repo": _REPO,
        "--worker": "host-a",
        "--sha": _SHA,
        "--ref": receipt.slot_ref(_RUN, 0),
        "--barrier": str(worker_dir / "go"),
        "--release": str(worker_dir / "release"),
        "--out": str(worker_dir / "result.json"),
        **(override or {}),
    }
    return ["--worker-create", *(arg for pair in options.items() for arg in pair)]


@pytest.mark.parametrize("rc", [0, 422])
def test_worker_report_is_complete_at_first_visibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: int
) -> None:
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_api", Mock(return_value=subprocess.CompletedProcess([], rc, "", "")))
    monkeypatch.setattr(receipt.socket, "gethostname", lambda: "test-worker")
    (tmp_path / "go").touch()
    (tmp_path / "release").touch()
    report = tmp_path / "result.json"
    original_open = Path.open
    original_replace = os.replace
    observed: list[bytes] = []

    def observe_open(path: Path, mode: str = "r", **kwargs: Any) -> IO[Any]:
        stream = original_open(path, mode, **kwargs)
        # Schedule the coordinator between creation and the worker's first write.
        if path == report and "w" in mode:
            observed.append(report.read_bytes())
        return stream

    def observe_replace(source: str, target: Path) -> None:
        original_replace(source, target)
        if Path(target) == report:
            observed.append(report.read_bytes())

    monkeypatch.setattr(Path, "open", observe_open)
    monkeypatch.setattr(os, "replace", observe_replace)
    assert receipt.main(_worker_args(tmp_path)) == 0
    assert observed == [report.read_bytes()]
    outcome = json.loads(observed[0])
    assert (outcome["worker"], outcome["rc"], outcome["sha"]) == ("host-a", rc, _SHA if rc == 0 else "")


def test_interrupted_worker_publication_leaves_no_ready_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_api", Mock(return_value=subprocess.CompletedProcess([], 422, "", "")))
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    (worker_dir / "go").touch()
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("publication failed")))
    with pytest.raises(OSError, match="publication failed"):
        receipt.main(_worker_args(worker_dir))
    assert list(worker_dir.iterdir()) == [worker_dir / "go"]


@pytest.mark.parametrize(
    ("flag", "override"),
    [
        (None, {}),
        ("0", {}),
        ("true", {}),
        ("1", {"--ref": "refs/heads/main"}),
        ("1", {"--ref": receipt.slot_ref("another-run", 0)}),
        ("1", {"--ref": receipt.slot_ref(_RUN, 1)}),
        ("1", {"--run-id": ""}),
        ("1", {"--run-id": "invalid/id"}),
        ("1", {"--worker": "unknown"}),
        ("1", {"--repo": "invalid"}),
        ("1", {"--repo": "org/.."}),
        ("1", {"--sha": _SHA[:7]}),
        ("1", {"--sha": "z" * 40}),
        ("1", {"--out": ""}),
        ("1", {"--barrier": ""}),
        ("1", {"--release": ""}),
    ],
)
def test_worker_refuses_before_any_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None, override: dict[str, str]
) -> None:
    if flag is None:
        monkeypatch.delenv(receipt.LIVE_ENV, raising=False)
    else:
        monkeypatch.setenv(receipt.LIVE_ENV, flag)
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    wait = Mock(return_value=False)
    api = Mock(side_effect=AssertionError("unexpected GitHub call"))
    monkeypatch.setattr(receipt, "_wait_for", wait)
    monkeypatch.setattr(receipt, "_api", api)
    assert receipt.main(_worker_args(worker_dir, override)) == 2
    wait.assert_not_called()
    api.assert_not_called()
    assert not list(worker_dir.iterdir())


@pytest.mark.parametrize(
    ("rc", "stderr", "conflict"),
    [
        (422, "", True),
        (422, "x" * 210 + " (HTTP 503)", False),
        (1, "x" * 210 + " (HTTP 422)", True),
        (1, "HTTP 422 " + "x" * 210 + " (HTTP 503)", False),
    ],
)
def test_coordinator_passes_scoped_arguments_to_both_workers(
    monkeypatch: pytest.MonkeyPatch, rc: int, stderr: str, conflict: bool
) -> None:
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_wait_for", lambda *args, **kwargs: True)
    api = Mock(
        side_effect=[subprocess.CompletedProcess([], 0, "", ""), subprocess.CompletedProcess([], rc, "", stderr)]
    )
    monkeypatch.setattr(receipt, "_api", api)

    def launch(command: list[str], **kwargs: object) -> Mock:
        pid = 101 if "host-a" in command else 102
        monkeypatch.setattr(receipt.os, "getpid", lambda: pid)
        assert receipt.main(command[3:]) == 0
        return Mock(pid=pid, **{"poll.return_value": None, "wait.return_value": _TERMINATED})

    monkeypatch.setattr(subprocess, "Popen", launch)
    ref = receipt.slot_ref(_RUN, 0)
    outcomes = _race()
    assert [(o.worker, o.rc, o.killed) for o in outcomes] == [("host-a", 0, True), ("host-b", rc, False)]
    assert receipt._is_ref_race(outcomes[1]) is conflict
    assert [c.kwargs["fields"] for c in api.call_args_list] == [[f"ref={ref}", f"sha={sha}"] for sha in _SHAS.values()]


def _race() -> list[receipt.CreateOutcome]:
    return receipt._process_contention(
        repo=_REPO,
        run_id=_RUN,
        ref=receipt.slot_ref(_RUN, 0),
        shas=_SHAS,
        run=subprocess.run,
        env={},
    )


@pytest.mark.parametrize(("exit_status", "killed"), [(0, False), (2, False), (_TERMINATED, True)])
def test_winner_exit_must_confirm_termination_before_release(
    monkeypatch: pytest.MonkeyPatch, exit_status: int, killed: bool
) -> None:
    winner = Mock(pid=101, **{"poll.return_value": None})
    loser = Mock(pid=102, **{"poll.return_value": 0, "wait.return_value": 0})
    monkeypatch.setattr(receipt.socket, "gethostname", lambda: "test-worker")
    released_at_wait: list[bool] = []

    def launch(command: list[str], **kwargs: object) -> Mock:
        first = "host-a" in command
        out = Path(command[command.index("--out") + 1])
        report = {
            "worker": "host-a" if first else "host-b",
            "hostname": "test-worker",
            "pid": winner.pid if first else loser.pid,
            "rc": 0 if first else 1,
            "sha": _SHA if first else "",
        }
        out.write_text(json.dumps(report), encoding="utf-8")
        release = Path(command[command.index("--release") + 1])

        def wait(timeout: float) -> int:
            assert timeout > 0
            winner.terminate.assert_called_once_with()
            released_at_wait.append(release.exists())
            winner.poll.return_value = exit_status
            return exit_status

        if first:
            winner.wait.side_effect = wait
        return winner if first else loser

    monkeypatch.setattr(subprocess, "Popen", launch)
    outcomes = _race()
    assert outcomes[0].killed is killed
    assert released_at_wait == [False]
    loser.terminate.assert_not_called()


def test_second_launch_failure_reaps_first_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    first = Mock(**{"poll.return_value": None})
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=[first, OSError("launch refused")]))
    with pytest.raises(OSError, match="launch refused"):
        _race()
    first.kill.assert_called_once_with()
    first.wait.assert_called_once()
    assert first.wait.call_args.kwargs["timeout"] > 0


def test_timeout_forces_stop_and_reaps_before_propagating(monkeypatch: pytest.MonkeyPatch) -> None:
    stuck = Mock(**{"poll.return_value": None})
    stuck.wait.side_effect = [subprocess.TimeoutExpired("worker", 30), 1]
    other = Mock(**{"poll.return_value": None})
    monkeypatch.setattr(subprocess, "Popen", Mock(side_effect=[stuck, other]))
    monkeypatch.setattr(receipt, "_wait_for", lambda *args, **kwargs: False)
    with pytest.raises(subprocess.TimeoutExpired):
        _race()
    stuck.kill.assert_called_once_with()
    assert stuck.wait.call_count == 2
    assert all(call.kwargs["timeout"] > 0 for call in stuck.wait.call_args_list)
    other.kill.assert_called_once_with()
    other.wait.assert_called_once()


def test_worker_samples_only_the_create_call(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    (tmp_path / "go").touch()
    (tmp_path / "release").touch()
    clock = Mock(return_value=12)
    monkeypatch.setattr(receipt.time, "monotonic_ns", clock)

    def create(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        clock.assert_called_once_with()
        clock.return_value = 23
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(receipt, "_api", create)
    assert receipt.main(_worker_args(tmp_path)) == 0
    report = json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))
    assert (report["started_ns"], report["finished_ns"]) == (12, 23)


@pytest.mark.parametrize(
    ("second", "overlaps"),
    [
        ({"started_ns": 21, "finished_ns": 30}, False),
        ({"started_ns": 20, "finished_ns": 30}, False),
        ({"started_ns": 1, "finished_ns": 10}, False),
        ({"started_ns": 15, "finished_ns": 15}, False),
        ({"started_ns": 17, "finished_ns": 13}, False),
        ({"started_ns": True, "finished_ns": 18}, False),
        ({"started_ns": "9", "finished_ns": 18}, False),
        ({"started_ns": 9, "finished_ns": 18.5}, False),
        ({"started_ns": 12}, False),
        ({}, False),
        ({"started_ns": 19, "finished_ns": 30}, True),
        ({"started_ns": 3, "finished_ns": 11}, True),
        ({"started_ns": 12, "finished_ns": 15}, True),
    ],
)
def test_local_receipt_requires_overlapping_create_calls(
    monkeypatch: pytest.MonkeyPatch, second: dict[str, object], overlaps: bool
) -> None:
    _check_local_race(monkeypatch, second, expected=overlaps)


@pytest.mark.parametrize(
    ("worker", "field", "value"),
    [
        ("host-a", "worker", "host-b"),
        ("host-b", "worker", "host-a"),
        ("host-a", "hostname", "different-host"),
        ("host-b", "hostname", None),
        ("host-a", "pid", 102),
        ("host-b", "pid", 101),
        ("host-a", "pid", "101"),
        ("host-b", "pid", 102.0),
        ("host-a", "rc", False),
        ("host-b", "rc", "422"),
        ("host-b", "sha", _SHA),
    ],
)
def test_local_receipt_rejects_unbound_worker_evidence(
    monkeypatch: pytest.MonkeyPatch, worker: str, field: str, value: object
) -> None:
    _check_local_race(
        monkeypatch, {"started_ns": 12, "finished_ns": 15}, expected=False, override=(worker, field, value)
    )


def _check_local_race(
    monkeypatch: pytest.MonkeyPatch,
    second: dict[str, object],
    *,
    expected: bool,
    override: tuple[str, str, object] | None = None,
) -> None:
    from tests.unit.test_wip_gate_live_receipt_5113 import _FakeGitHub

    server = _FakeGitHub()
    processes: list[Mock] = []
    monkeypatch.setattr(receipt.socket, "gethostname", lambda: "test-worker")

    def launch(command: list[str], **kwargs: object) -> Mock:
        def option(flag: str) -> str:
            return command[command.index(flag) + 1]

        sha, ref = option("--sha"), option("--ref")
        result = server.runner(
            ["gh", "api", f"repos/{_REPO}/git/refs", "-X", "POST", "-f", f"ref={ref}", "-f", f"sha={sha}"]
        )
        winner = result.returncode == 0
        timing = {"started_ns": 10, "finished_ns": 20} if winner else second
        worker = option("--worker")
        pid = 101 + len(processes)
        report = {"worker": worker, "hostname": "test-worker", "pid": pid, **timing}
        report.update(rc=result.returncode, sha=sha if winner else "")
        if override and override[0] == worker:
            report[override[1]] = override[2]
        Path(option("--out")).write_text(json.dumps(report), encoding="utf-8")
        proc = Mock(
            pid=pid,
            **{
                "poll.return_value": None if winner else 0,
                "wait.return_value": _TERMINATED if winner else 0,
            },
        )
        proc.wait.side_effect = lambda **_: _finish(proc)
        processes.append(proc)
        return proc

    def _finish(proc: Mock) -> int:
        proc.poll.side_effect = None
        proc.poll.return_value = proc.wait.return_value
        return int(proc.wait.return_value)

    monkeypatch.setattr(subprocess, "Popen", launch)
    result = receipt.run_receipt(repo=_REPO, run_id=_RUN, run=server.runner, enable_live=True)
    assert result.ok is expected, result.to_dict()
    assert result.events[0]["result"] == ("one_winner" if expected else "failed")
    if not expected:
        assert [event["phase"] for event in result.events] == ["contention", "cleanup"]
        assert server.deletes == [receipt.slot_ref(_RUN, 0)]
    if override:
        bad_worker = 0 if override[0] == "host-a" else 1
        processes[bad_worker].terminate.assert_not_called()
        detail = result.events[0]["detail"]
        assert isinstance(detail, dict) and detail["outcomes"][bad_worker]["rc"] == -1
    assert not server.refs
    for proc in processes:
        proc.wait.assert_called_once()
