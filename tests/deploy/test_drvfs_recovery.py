"""Only simulated namespace and service operations. Never touch a real mount."""

import errno
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from subprocess import TimeoutExpired
from unittest.mock import Mock

import pytest
from staff.store import RunRecord, RunStore

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "deploy"))
pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="WSL only")


STALE = (12, 0, errno.EIO)
DEAD = (12, errno.EIO, errno.EIO)


@pytest.fixture
def store(tmp_path):
    with closing(RunStore(tmp_path / "staff.db")) as db:
        yield db


@pytest.fixture
def recovery(store, monkeypatch):
    import drvfs_recovery as recovery

    monkeypatch.setenv("STAFF_RUNS_DB", str(store.path))
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS messages (author_kind TEXT, delivery TEXT)")
    monkeypatch.setattr(recovery, "inspect_mounts", Mock(return_value=STALE))
    monkeypatch.setattr(recovery, "command", Mock())
    monkeypatch.setattr(recovery, "fetch_staff_activity", Mock(return_value=0))
    return recovery


@pytest.mark.parametrize("root", [0, errno.EIO])
def test_only_remount_dead_root_then_verify_new_namespace(recovery, tmp_path, root):
    views = [DEAD] if root else []
    recovery.inspect_mounts.side_effect = [*views, STALE, STALE, (34, 0, 0)]
    assert recovery.heal(tmp_path) == "recovered"
    expected = ["repair"] if root else []
    assert [c.args[-1] for c in recovery.command.call_args_list] == [*expected, "runner-dashboard.service"]
    assert recovery.fetch_staff_activity.call_args.kwargs["require_fence"]


@pytest.mark.parametrize("current", [(34, 0, errno.EIO), (12, 0, 0), DEAD, (12, 0, errno.ENOENT)])
def test_restart_requires_same_fault_after_staff_check(recovery, tmp_path, current):
    def idle(*args, **kwargs):
        recovery.inspect_mounts.return_value = current
        return 0

    recovery.fetch_staff_activity.side_effect = idle
    assert recovery.heal(tmp_path) == "deferred"
    recovery.command.assert_not_called()
    assert not (tmp_path / "drvfs-attempts").exists()


@pytest.mark.parametrize("count", [2, None, False, "unavailable"])
def test_busy_or_unknown_never_restarts(recovery, tmp_path, count):
    result = recovery.ActivityUnavailableError() if count == "unavailable" else count
    recovery.fetch_staff_activity.side_effect = [result] * 4
    for _ in range(4):
        assert recovery.heal(tmp_path) == "deferred"
    recovery.command.assert_not_called()


@pytest.mark.parametrize("code", [errno.ENOENT, errno.EACCES, errno.ETIMEDOUT])
def test_non_io_errors_are_not_permission_to_repair(recovery, tmp_path, code):
    recovery.inspect_mounts.return_value = (12, code, code)
    assert recovery.heal(tmp_path) == "unknown"
    recovery.command.assert_not_called()


def test_stale_or_unchanged_pid_trips_breaker_until_healthy(recovery, tmp_path):
    for _ in range(3):
        recovery.inspect_mounts.side_effect = [STALE, STALE, (12, 0, 0)]
        assert recovery.heal(tmp_path) == "failed"
    recovery.inspect_mounts.side_effect = None
    assert recovery.heal(tmp_path) == "alert"
    assert recovery.command.call_count == 3
    recovery.inspect_mounts.return_value = (34, 0, 0)
    assert recovery.heal(tmp_path) == "healthy"


def test_no_run_can_start_or_resume_between_count_and_restart(recovery, tmp_path, store):
    waiting = RunRecord("paused", "role", "agent", None, "m", "repo", "prompt", "", "", status="needs_input")
    new = RunRecord("new", "role", "agent", None, "m", "repo", "prompt", "", "")
    store.create_run(waiting)

    def race(*args, **kwargs):
        with pytest.raises(BlockingIOError):
            store.create_run(new)
        with pytest.raises(BlockingIOError):
            store.update_run("paused", status="running")
        with pytest.raises(BlockingIOError):
            store.compare_and_set_run_status("paused", expected="needs_input", status="running")
        return 0

    recovery.fetch_staff_activity.side_effect = recovery.command.side_effect = race
    recovery.inspect_mounts.side_effect = [STALE, STALE, (34, 0, 0)]
    assert recovery.heal(tmp_path) == "recovered"
    store.create_run(new)


@pytest.mark.parametrize("root,service", [(0, errno.EIO), (errno.ETIMEDOUT, errno.EIO), (errno.EIO, errno.ETIMEDOUT)])
def test_probe_reads_both_views_with_timeout(monkeypatch, root, service):
    import drvfs_helper as helper

    probes = [TimeoutExpired("stat", 4) if n == errno.ETIMEDOUT else str(n).encode() for n in (root, service)]
    run = Mock(side_effect=[b"12\n", *probes, b"12\n"])
    monkeypatch.setattr(helper.subprocess, "check_output", run)
    assert helper.inspect_mounts() == (12, root, service)
    assert [call.args[0][-1] for call in run.call_args_list[1:3]] == ["/mnt/c/Users", "/proc/12/root/mnt/c/Users"]
    assert all(0 < call.kwargs["timeout"] <= 5 for call in run.call_args_list)


def test_exclusive_restart_guard_blocks_existing_run_store(store):
    import fcntl

    with Path(f"{store.path}.admission").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        with pytest.raises(BlockingIOError):
            store.create_run(RunRecord("race", "role", "agent", None, "m", "repo", "prompt", "", ""))


@pytest.mark.parametrize("source", [r"C:\134", r"D:\134", "tmpfs"])
def test_helper_limits_repair_to_confirmed_c_drive(monkeypatch, source):
    import drvfs_helper as helper

    row = f"25 1 0:2 / /mnt/c rw - 9p {source} rw,aname=drvfs"
    monkeypatch.setattr(Path, "read_text", lambda _: row)
    run = Mock()
    monkeypatch.setattr(helper.subprocess, "run", run)
    monkeypatch.setattr(helper, "probe", lambda _: errno.ENOENT)
    with pytest.raises(RuntimeError):
        helper.repair()
    run.assert_not_called()
    monkeypatch.setattr(helper, "probe", lambda _: errno.EIO)
    if source == r"C:\134":
        helper.repair()
        assert [c.args[0][0] for c in run.call_args_list] == ["/usr/bin/umount", "/usr/bin/mount"]
    else:
        with pytest.raises(RuntimeError):
            helper.repair()
        run.assert_not_called()


def test_dead_root_blocks_overlapping_repair_and_service_restart(recovery, tmp_path):
    def overlap(*args):
        recovery.command.side_effect = None
        assert recovery.heal(tmp_path) == "deferred"

    recovery.command.side_effect = overlap
    recovery.inspect_mounts.return_value = DEAD
    assert recovery.heal(tmp_path) == "failed"
    assert (tmp_path / "drvfs-attempts").read_text() == "1 0"
    recovery.command.assert_called_once_with(recovery.HELPER, "repair")
    recovery.fetch_staff_activity.assert_not_called()


def test_busy_store_is_not_fenced_while_polling(recovery, tmp_path, monkeypatch, store):
    store.create_run(RunRecord("busy", "role", "agent", None, "m", "repo", "prompt", "", ""))
    monkeypatch.setattr(recovery, "admission", Mock(side_effect=AssertionError("queued run")))
    assert recovery.heal(tmp_path) == "deferred"
    recovery.command.assert_not_called()


def test_successful_last_remount_preserves_restart_after_staff_deferral(recovery, tmp_path):
    recovery.inspect_mounts.side_effect = [DEAD] * 5 + [STALE] * 3 + [(34, 0, 0)]
    recovery.fetch_staff_activity.side_effect = [1, 0]
    assert [recovery.heal(tmp_path) for _ in range(2)] == ["failed", "failed"]
    assert recovery.heal(tmp_path) == "deferred"
    assert [call.args[-1] for call in recovery.command.call_args_list] == ["repair"] * 3
    assert recovery.heal(tmp_path) == "recovered"
    assert recovery.command.call_args.args[-1] == "runner-dashboard.service"


def test_recurring_root_failure_stops_remounts_while_staff_are_busy(recovery, tmp_path):
    recovery.inspect_mounts.side_effect = [DEAD, STALE] * 4
    recovery.fetch_staff_activity.return_value = 1
    assert [recovery.heal(tmp_path) for _ in range(3)] == ["deferred"] * 3
    assert recovery.heal(tmp_path) == "alert"
    assert [call.args[-1] for call in recovery.command.call_args_list] == ["repair"] * 3
    recovery.inspect_mounts.side_effect = [(34, 0, 0), DEAD, (34, 0, 0)]
    assert recovery.heal(tmp_path) == "healthy"
    assert recovery.heal(tmp_path) == "recovered"


@pytest.mark.parametrize("saved", ["-1 0", "0 -1", "4 0", "1", "0 0 0", "bad", "0 0x"])
def test_invalid_retry_state_blocks_repair_and_restart(recovery, tmp_path, saved):
    state = tmp_path / "drvfs-attempts"
    state.write_text(saved)
    recovery.inspect_mounts.return_value = DEAD if saved.startswith("-") else STALE
    result = recovery.heal(tmp_path)
    recovery.command.assert_not_called()
    assert result == "alert"
    assert state.read_text() == saved
