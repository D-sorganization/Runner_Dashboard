"""Hub serving SHA compared with origin/main (#4919).

Operators read this from ``/api/health`` and ``/api/staff/summary`` to see
whether a merged fix is the commit the hub process is actually running.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from typing import Any

from auto_arm_contract import compare_serving_sha

_READ_ORIGIN_ENV = "AUTO_ARM_READ_ORIGIN_MAIN"


def _env_flag(source: Mapping[str, str], name: str) -> bool:
    return source.get(name, "").strip().casefold() in {"1", "true", "yes", "on"}


def _read_origin_main(source: Mapping[str, str]) -> str | None:
    """Read ``origin/main`` only when explicitly enabled. Post: None on any failure."""
    if not _env_flag(source, _READ_ORIGIN_ENV):
        return None
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "origin/main"],
            check=False,
            capture_output=True,
            text=True,
            timeout=2,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def hub_serving_status(
    *,
    deployed_sha: str | None = None,
    origin_main_sha: str | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Report the running hub SHA and whether it matches origin/main.

    Pre: an explicit ``deployed_sha`` wins over ``DASHBOARD_GIT_SHA``.
    Post: the dict always has ``serving_sha``, ``origin_main_sha``, and
    ``serving_matches_origin_main``. Git is not invoked unless
    ``AUTO_ARM_READ_ORIGIN_MAIN`` is set. This function does not raise.
    """
    try:
        source = os.environ if env is None else env
        serving = deployed_sha if deployed_sha is not None else source.get("DASHBOARD_GIT_SHA", "unknown")
        origin = origin_main_sha
        if origin is None:
            origin = source.get("ORIGIN_MAIN_SHA", "").strip() or _read_origin_main(source)
        return compare_serving_sha(str(serving or "unknown"), origin)
    except Exception:  # noqa: BLE001 — health and summary must keep answering
        return {"serving_sha": "unknown", "origin_main_sha": None, "serving_matches_origin_main": False}


def summary_fields(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The serving-SHA object merged into ``/api/staff/summary``."""
    return hub_serving_status(env=env)
