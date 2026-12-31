"""Linux restart interlock shared by staff writers and the WSL watchdog."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def admission(resource: Path, *, exclusive: bool = False, active: bool = True) -> Iterator[None]:
    """Lock a stable sidecar even when the protected file is replaced."""
    if not active or sys.platform != "linux":
        if exclusive:
            raise OSError("restart fencing requires Linux")
        yield
        return
    import fcntl

    # Never open and close the SQLite inode here: that could release SQLite's POSIX locks.
    with Path(f"{resource.resolve()}.admission").open("a") as guard:
        fcntl.flock(guard, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        yield


def admission_paused(database: Path) -> bool:
    """A live acknowledgement prevents an older service from being restarted."""
    if not Path(f"{database.resolve()}.admission").exists():
        return False
    try:
        with admission(database):
            return False
    except BlockingIOError:
        return True
