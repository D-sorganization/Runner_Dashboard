"""Issue #4393: the backend's lock modules must type-check on Windows too.

The mypy pre-push hook checks the host's ``sys.platform``, so a Windows laptop
type-checks the POSIX half of every ``os.name`` guard that Linux CI skips.
typeshed declares ``fcntl`` and its members only for POSIX, so direct
``fcntl.flock`` / ``fcntl.LOCK_*`` access reported ``[attr-defined]`` and failed
``pre-commit run mypy`` on the operator's Windows host while CI stayed green.

``backend/fcntl_compat.py`` re-exports the module typed as ``Any``; this test
reproduces the Windows hook against the lock modules so the gap cannot regress
unnoticed (CI runs on Linux and would otherwise never see it).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_LOCK_MODULES = (
    _REPO / "backend" / "fcntl_compat.py",
    _REPO / "backend" / "private_role_lease.py",
    _REPO / "backend" / "report_run.py",
    _REPO / "backend" / "staff" / "run_admission.py",
)


def test_lock_modules_typecheck_under_the_windows_platform() -> None:
    """Pinned mypy, ``--platform win32``: the pre-push hook's Windows view of these files."""
    pytest.importorskip("mypy", reason="mypy is a dev dependency; the pre-push hook owns this check")
    completed = subprocess.run(
        [sys.executable, "-m", "mypy", "--platform", "win32", *(str(path) for path in _LOCK_MODULES)],
        cwd=_REPO,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    diagnostics = completed.stdout + completed.stderr
    attr_errors = [line for line in diagnostics.splitlines() if "[attr-defined]" in line]
    assert not attr_errors, "POSIX-only fcntl members leaked into the Windows typecheck:\n" + "\n".join(attr_errors)
    assert completed.returncode == 0, diagnostics
