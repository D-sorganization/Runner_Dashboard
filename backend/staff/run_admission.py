"""Linux restart interlock shared by staff writers and the WSL watchdog."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def admission(database: Path, *, exclusive: bool = False, active: bool = True) -> Iterator[None]:
    """Hold across the autocommit or the entire idle-check/restart interval."""
    if not active or sys.platform != "linux":
        if exclusive:
            raise OSError("restart fencing requires Linux")
        yield
        return
    import fcntl

    # Never open and close the SQLite inode here: that could release SQLite's POSIX locks.
    with Path(f"{database.resolve()}.admission").open("a") as guard:
        fcntl.flock(guard, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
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
