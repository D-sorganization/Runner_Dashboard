"""Unprivileged self-heal coordinator for the WSL system unit."""

import errno
import os
import re
import subprocess
from pathlib import Path

from node_auto_deploy.activity import (
    ActivityUnavailableError,
    fetch_staff_activity,
    local_activity_count,
    staff_database_path,
)
from staff.run_admission import admission

HELPER = "/usr/local/sbin/rd-drvfs"


def command(*args: str) -> str:
    # Let systemd finish its stop/start job before releasing the admission lock.
    timeout = 45 if args[0] == HELPER else None
    return subprocess.check_output(["/usr/bin/sudo", "-n", *args], timeout=timeout, text=True).strip()


def inspect_mounts() -> tuple[int, int, int]:
    pid, root, service = map(int, command(HELPER, "inspect").split())
    return pid, root, service


def heal(directory: Path) -> str:
    """Count attempted repairs, never charge staff deferrals against the retry budget."""
    state = directory / "drvfs-attempts"
    pid, root, service = inspect_mounts()
    if root == service == 0:
        state.unlink(missing_ok=True)
        return "healthy"
    try:
        with state.open("rb") as source:
            saved = source.read(4)
    except FileNotFoundError:
        saved = b"0 0"
    if not re.fullmatch(rb"[0-3] [0-3]", saved):
        return "alert"
    remounts, restarts = map(int, saved.split())
    if restarts == 3 or (root and remounts == 3):
        return "alert"
    if root not in (0, errno.EIO) or (not root and service != errno.EIO):
        return "unknown"

    def save_attempts(repairs: int, launches: int) -> None:
        temp = state.with_suffix(".tmp")
        temp.write_text(f"{repairs} {launches}")
        temp.replace(state)

    if root:
        remounts += 1
        save_attempts(remounts, restarts)
        command(HELPER, "repair")
        pid, root, service = inspect_mounts()
        if root or service not in (0, errno.EIO):
            return "failed"
        if not service:
            state.unlink()
            return "recovered"
    database = staff_database_path()
    try:
        # Avoid disrupting active work. The authoritative second count is under lock.
        if local_activity_count(database):
            return "deferred"
        with admission(database, exclusive=True):
            count = fetch_staff_activity(
                "http://127.0.0.1:" + os.environ.get("DASHBOARD_PORT", "8321"),
                os.environ.get("HUB_FLEET_TOKEN"),
                database,
                require_fence=True,
            )
            if type(count) is not int or count != 0 or inspect_mounts() != (pid, 0, errno.EIO):
                return "deferred"
            save_attempts(remounts, restarts + 1)
            command("/usr/bin/systemctl", "restart", "runner-dashboard.service")
    except (ActivityUnavailableError, BlockingIOError):
        return "deferred"
    new_pid, root, service = inspect_mounts()
    if new_pid == pid or root or service:
        return "failed"
    state.unlink()
    return "recovered"


if __name__ == "__main__":
    import sys

    try:
        result = heal(Path.home() / ".config/runner-dashboard")
    except (OSError, ValueError, subprocess.SubprocessError):
        result = "failed"
    sys.stdout.write(result + "\n")
