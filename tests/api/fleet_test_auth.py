"""Shared fleet-peer auth helpers for tests/api (#4850 fail-closed fleet reads).

``require_fleet_peer`` answers 401 to unauthenticated callers when
``HUB_FLEET_TOKEN`` is unset, so payload tests that exercise fleet- or
coordination-gated reads must present the fleet bearer. Tests that assert the
anonymous 401/403 perimeter build their own clients and deliberately do not
use these helpers.
"""

from __future__ import annotations

import pytest

FLEET_TOKEN = "test-fleet-peer-token"  # pragma: allowlist secret


def fleet_read_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Configure the hub fleet token for the test and return its bearer header."""
    monkeypatch.setenv("HUB_FLEET_TOKEN", FLEET_TOKEN)
    return {"Authorization": f"Bearer {FLEET_TOKEN}"}
