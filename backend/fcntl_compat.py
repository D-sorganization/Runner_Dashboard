"""Typed access to the POSIX-only ``fcntl`` module (issue #4393).

typeshed declares ``fcntl`` and its members only for POSIX, but mypy does not
narrow on ``os.name`` (a plain ``str``) and checks both branches of a platform
guard. A Windows host therefore reports ``[attr-defined]`` for every direct
``fcntl.flock`` / ``fcntl.LOCK_*`` access and fails ``pre-commit run mypy``
even though that branch never runs there -- CI, which is Linux, never saw it.

Re-exporting the module typed as ``Any`` keeps call sites type-clean on every
host without weakening the runtime contract: on Windows ``fcntl`` is ``None``
and each caller keeps its existing platform guard.
"""

from __future__ import annotations

from typing import Any

try:
    import fcntl as _fcntl  # type: ignore[import-not-found,unused-ignore]
except ImportError:  # pragma: no cover - Windows-only path
    _fcntl = None  # type: ignore[assignment]

__all__ = ["fcntl"]

# POSIX members are absent from the Windows typeshed, so expose ``Any``.
fcntl: Any = _fcntl
