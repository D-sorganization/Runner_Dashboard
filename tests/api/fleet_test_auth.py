"""Shared fleet-peer auth helpers for tests/api (#4850 trim-consistent bearers).

Payload tests present the fleet bearer so they never depend on the ambient
``HUB_FLEET_TOKEN``: with a token configured, gated fleet and coordination
reads require it; with none, coordination reads still fail closed while
telemetry stays tailnet-public (#4851). Tests that assert the anonymous
401/403 perimeter build their own clients and deliberately do not use these
helpers.
"""

from __future__ import annotations

import pytest

FLEET_TOKEN = "test-fleet-peer-token"  # pragma: allowlist secret


def fleet_read_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Configure the hub fleet token for the test and return its bearer header."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", FLEET_TOKEN)
    return {"Authorization": f"Bearer {FLEET_TOKEN}"}
