"""Timestamp parsing only, without constructing any approval records."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from private_mode import ClassificationError
from private_mode_approvals import _parse_iso_utc

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" 2026-01-01T14:30:00Z ", datetime(2026, 1, 1, 14, 30, tzinfo=UTC)),
        ("2024-03-01T00:15:00.125+01:00", datetime(2024, 2, 29, 23, 15, 0, 125000, tzinfo=UTC)),
        ("2025-12-31T22:15:00-03:30", datetime(2026, 1, 1, 1, 45, tzinfo=UTC)),
    ],
)
def test_timestamp_normalizes_to_utc(raw: str, expected: datetime) -> None:
    parsed = _parse_iso_utc(raw, "sample")
    assert parsed.tzinfo is UTC
    assert parsed == expected


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (None, "timestamp must be a non-empty str"),
        ("   ", "timestamp must be a non-empty str"),
        ("2025-02-29T12:00:00Z", "invalid ISO-8601 timestamp"),
        ("2026-01-01T12:00:00", "timestamp must include UTC offset"),
    ],
)
def test_timestamp_errors_identify_the_field(raw: Any, reason: str) -> None:
    with pytest.raises(ClassificationError, match=rf"^sample: {reason}$"):
        _parse_iso_utc(raw, "sample")
