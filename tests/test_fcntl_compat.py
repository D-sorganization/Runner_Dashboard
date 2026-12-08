"""Contract tests for ``backend/fcntl_compat.py`` (issue #4393).

The shim exists so Windows hosts type-check the lock callers. Its runtime
contract is deliberately narrow: ``fcntl`` is the POSIX module when it can be
imported, and ``None`` otherwise. Callers branch on that ``None`` before using
the module, so both outcomes must be observable and stable.
"""

from __future__ import annotations

import importlib
import sys
from types import ModuleType

import fcntl_compat
import pytest


def _platform_fcntl() -> ModuleType | None:
    """Return the real ``fcntl`` module, or ``None`` on hosts that lack it."""

    try:
        return importlib.import_module("fcntl")
    except ImportError:
        return None


def test_all_exports_only_fcntl() -> None:
    """Postcondition: the shim exposes exactly the ``fcntl`` name."""

    assert fcntl_compat.__all__ == ["fcntl"]


def test_exposes_the_platform_fcntl_module_or_none() -> None:
    """Postcondition: ``fcntl`` aliases the platform module, or ``None`` if absent."""

    expected = _platform_fcntl()

    assert fcntl_compat.fcntl is expected


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX-only fcntl members")
def test_posix_module_carries_the_members_callers_use() -> None:
    """The POSIX branch must provide ``flock`` and the lock flags callers pass."""

    fcntl = fcntl_compat.fcntl

    assert fcntl is not None
    assert callable(fcntl.flock)
    assert isinstance(fcntl.LOCK_EX, int)
    assert isinstance(fcntl.LOCK_UN, int)
    assert isinstance(fcntl.LOCK_NB, int)


def test_import_falls_back_to_none_when_fcntl_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """Windows path: a missing ``fcntl`` yields ``None`` instead of ``ImportError``."""

    # ``None`` in ``sys.modules`` makes ``import fcntl`` raise ImportError, which
    # reproduces the Windows branch without needing a Windows host.
    monkeypatch.setitem(sys.modules, "fcntl", None)
    try:
        reloaded = importlib.reload(fcntl_compat)
        assert reloaded.fcntl is None
    finally:
        monkeypatch.undo()
        importlib.reload(fcntl_compat)
