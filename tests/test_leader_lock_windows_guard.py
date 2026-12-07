"""Issue #4977: leader election must not break startup on non-POSIX hosts.

Startup treats ``ImportError`` from ``_acquire_leader_lock`` as "run as leader
without a file lock", but ``_leader_lock_candidate_paths`` interpolated
``os.getuid()`` eagerly, so every Windows caller of the startup lifespan died
with ``AttributeError`` before that contract could apply. These tests pin the
platform-safe contract and run on both hosts.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def test_candidate_paths_resolve_without_getuid(monkeypatch: pytest.MonkeyPatch) -> None:
    """Lock candidates must build on a platform where ``os.getuid`` does not exist."""
    import server  # noqa: PLC0415

    monkeypatch.delenv("DASHBOARD_LEADER_LOCK_PATH", raising=False)
    monkeypatch.delattr(os, "getuid", raising=False)

    paths = server._leader_lock_candidate_paths()

    assert paths
    assert not any("/run/user/" in path for path in paths)


def test_acquire_leader_lock_raises_import_error_off_posix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A non-POSIX caller must get ``ImportError`` (startup's no-file-lock path), not a lock."""
    import server  # noqa: PLC0415

    monkeypatch.setattr(os, "name", "nt")
    monkeypatch.setattr(server, "_leader_lock_candidate_paths", lambda: [str(tmp_path / "leader.lock")])
    monkeypatch.setattr(server, "_leader_lock_fd", None, raising=False)

    try:
        with pytest.raises(ImportError):
            server._acquire_leader_lock()
        assert server._leader_lock_fd is None
    finally:
        if server._leader_lock_fd is not None:
            server._leader_lock_fd.close()
            server._leader_lock_fd = None
