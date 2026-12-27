"""Offline checks for the CLI boundary of the live receipt workers (#5395, #5474)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

from staff import wip_gate_live_receipt as receipt

pytestmark = pytest.mark.unit

_REPO = "example/project"
_RUN = "receipt-test-1"
_SHA = "a" * 40
_SHAS = {"host-a": _SHA, "host-b": "b" * 40}
_TERMINATED = 1 if sys.platform == "win32" else -signal.SIGTERM


def _worker_argv(tmp_path: Path, *, out: Path | None = None) -> list[str]:
    """Worker CLI argv for a report written under ``tmp_path`` (barrier/release stay unparsed)."""
    return [
        "--worker-create",
        "--run-id",
        _RUN,
        "--gh",
        "gh",
        "--repo",
        _REPO,
        "--worker",
        "host-a",
        "--sha",
        _SHA,
        "--ref",
        receipt.slot_ref(_RUN, 0),
        "--barrier",
        str(tmp_path / "go"),
        "--release",
        str(tmp_path / "release"),
        "--out",
        str(out or (tmp_path / "host-a.json")),
    ]


def _publish_worker_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    rc: int,
    stderr: str = "",
) -> list[str]:
    """Run the real worker CLI boundary with a mocked GitHub transport; return polled paths."""
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_api", lambda *args, **kwargs: subprocess.CompletedProcess([], rc, "", stderr))
    waited: list[str] = []

    def fake_wait(path: Path, **kwargs: object) -> bool:
        waited.append(path.name)
        return True

    monkeypatch.setattr(receipt, "_wait_for", fake_wait)
    assert receipt.main(_worker_argv(tmp_path)) == 0
    return waited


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
    options = {
        "--run-id": _RUN,
        "--repo": _REPO,
        "--worker": "host-a",
        "--sha": _SHA,
        "--ref": receipt.slot_ref(_RUN, 0),
        "--barrier": str(worker_dir / "go"),
        "--release": str(worker_dir / "release"),
        "--out": str(worker_dir / "result.json"),
        **override,
    }
    wait = Mock(return_value=False)
    api = Mock(side_effect=AssertionError("unexpected GitHub call"))
    monkeypatch.setattr(receipt, "_wait_for", wait)
    monkeypatch.setattr(receipt, "_api", api)
    argv = ["--worker-create", *(arg for pair in options.items() for arg in pair)]
    assert receipt.main(argv) == 2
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
        assert receipt.main(command[3:]) == 0
        return Mock(**{"poll.return_value": None, "wait.return_value": _TERMINATED})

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
    winner = Mock(**{"poll.return_value": None})
    loser = Mock(**{"poll.return_value": 0, "wait.return_value": 0})
    released_at_wait: list[bool] = []

    def launch(command: list[str], **kwargs: object) -> Mock:
        first = "host-a" in command
        out = Path(command[command.index("--out") + 1])
        out.write_text('{"rc": 0}' if first else '{"rc": 1}', encoding="utf-8")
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


def test_report_becomes_visible_only_with_complete_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Visibility window (#5474): existence of the report is the coordinator's readiness signal.

    ``Path.write_text`` creates the final path before any JSON lands on it, so a coordinator
    scheduled inside that window reads an empty file and records a lost report for a worker
    whose ref create actually succeeded. Publication must be one atomic operation.
    """
    target = tmp_path / "host-a.json"
    in_place: list[str] = []
    published: list[tuple[str, bool]] = []

    real_write_text = Path.write_text

    def tripwire(self: Path, data: str = "", **kwargs: object) -> int:
        if self == target:
            in_place.append(self.name)
        return real_write_text(self, data, **kwargs)

    real_replace = os.replace

    def observe_rename(src: object, dst: object, *args: object, **kwargs: object) -> object:
        if Path(str(dst)) == target:
            published.append((Path(str(src)).read_text(encoding="utf-8"), target.exists()))
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", tripwire)
    monkeypatch.setattr(os, "replace", observe_rename)
    _publish_worker_report(tmp_path, monkeypatch, rc=0)

    assert not in_place, "the report was created in place: readers can see it before its JSON is complete"
    assert len(published) == 1, f"expected one atomic publish, observed {published}"
    body, existed_before = published[0]
    assert existed_before is False, "the final path already existed when publication replaced it"
    assert json.loads(body) == json.loads(target.read_text(encoding="utf-8"))
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".json"] == ["host-a.json"], (
        "publication left a temporary sibling behind"
    )


def test_interrupted_publication_never_leaves_a_half_written_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An interrupted publish must fail closed as a *missing* report, never an empty one."""
    target = tmp_path / "host-a.json"
    real_replace = os.replace

    def interrupted(src: object, dst: object, *args: object, **kwargs: object) -> object:
        if Path(str(dst)) == target:
            raise OSError("publish interrupted")
        return real_replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(os, "replace", interrupted)
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_api", lambda *args, **kwargs: subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(receipt, "_wait_for", lambda *args, **kwargs: True)
    with pytest.raises(OSError, match="publish interrupted"):
        receipt.main(_worker_argv(tmp_path, out=target))

    assert not target.exists(), "a half-published report would read as a readiness signal"
    assert not [p for p in tmp_path.iterdir() if p.suffix == ".json"], "an interrupted publish left litter behind"


def test_winner_publishes_every_report_field_before_holding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The winner's report keeps all fields and the ref hold that the parent kills into."""
    waited = _publish_worker_report(tmp_path, monkeypatch, rc=0)

    assert json.loads((tmp_path / "host-a.json").read_text(encoding="utf-8")) == {
        "worker": "host-a",
        "hostname": socket.gethostname(),
        "pid": os.getpid(),
        "rc": 0,
        "sha": _SHA,
        "detail": "",
    }
    assert waited == ["go", "release"]


def test_loser_publishes_conflict_and_never_holds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The loser's report carries the conflict status and it returns without holding the ref."""
    waited = _publish_worker_report(tmp_path, monkeypatch, rc=1, stderr="HTTP 422 Reference already exists")

    report = json.loads((tmp_path / "host-a.json").read_text(encoding="utf-8"))
    assert report["rc"] == 1 and report["sha"] == ""
    assert receipt._http_status(report["rc"], report["detail"]) == 422
    assert waited == ["go"]
