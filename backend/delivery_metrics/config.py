"""Delivery metrics feature surface (default on; set the flag to ``false`` to opt out)."""

from __future__ import annotations

import os

from dashboard_config import ORG, _env_flag

_FLAG_ENV = "DASHBOARD_ENABLE_DELIVERY_METRICS"


def delivery_metrics_enabled() -> bool:
    """Return True when the delivery-metrics stack is enabled."""
    return _env_flag(_FLAG_ENV, default=True)


def delivery_metrics_repos() -> list[str]:
    """Repos to sync (``owner/name``). Defaults to the active fleet (#5218)."""
    raw = os.environ.get("DELIVERY_METRICS_REPOS", "").strip()
    if raw:
        return [part.strip() for part in raw.split(",") if part.strip()]
    from coordination.board import fleet_repos  # noqa: PLC0415 - heavy import, only needed for the default

    return [repo if "/" in repo else f"{ORG}/{repo}" for repo in fleet_repos()]
