"""Contract tests for the shared head-SHA validator (#5303, panel th_05d640687afb).

The validator is the single definition of "this string is a head we checked".
It must reject wrong types (including bool), empty/whitespace, non-hex and
out-of-range lengths, and return one canonical lowercase form.
"""

from __future__ import annotations

import math
from typing import Any

import pytest
from head_sha import (
    FULL_SHA_CHARS,
    HEAD_MAX_CHARS,
    HEAD_MIN_CHARS,
    HeadShaError,
    head_sha_or_empty,
    is_head_sha,
    normalize_head_sha,
)

SHA40 = "c9c48dd4d64d02a5f9887c385928c55daec65a9e"  # pragma: allowlist secret (public RD head SHA)
SHA64 = "a" * 64  # pragma: allowlist secret
SHORT = "c9c48dd"  # pragma: allowlist secret


@pytest.mark.parametrize("value", [SHA40, SHA40.upper(), "  " + SHA40 + "\n", SHORT, SHA64])
def test_accepted_forms_normalize_to_lowercase_hex(value: str) -> None:
    assert normalize_head_sha(value) == value.strip().lower()
    assert is_head_sha(value) is True


@pytest.mark.parametrize(
    "value",
    [
        None,
        12345678,
        True,
        False,
        float("nan"),
        float("inf"),
        math.nan,
        "",
        "   ",
        "z" * 40,
        "c9c4 8dd",
        "c9c48d",  # 6 chars, below the short-OID floor
        SHA64 + "a",  # 65 chars
        ["c9c48dd"],
    ],
)
def test_rejected_values_raise_head_sha_error(value: Any) -> None:
    with pytest.raises(HeadShaError):
        normalize_head_sha(value)
    assert is_head_sha(value) is False
    assert head_sha_or_empty(value) == ""


def test_lenient_adapter_returns_canonical_or_empty() -> None:
    assert head_sha_or_empty("  " + SHA40.upper() + "  ") == SHA40
    assert head_sha_or_empty("not-a-sha") == ""


@pytest.mark.parametrize("value", [SHA40, SHORT, SHA64])
def test_default_bounds_cover_short_and_full_object_ids(value: str) -> None:
    assert HEAD_MIN_CHARS <= len(value) <= HEAD_MAX_CHARS
    assert is_head_sha(value, min_chars=HEAD_MIN_CHARS, max_chars=HEAD_MAX_CHARS)


@pytest.mark.parametrize("value", [SHORT, SHA64])
def test_exact_width_bounds_reject_other_widths(value: str) -> None:
    assert is_head_sha(value, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS) is False
    assert is_head_sha(SHA40, min_chars=FULL_SHA_CHARS, max_chars=FULL_SHA_CHARS) is True


@pytest.mark.parametrize(
    "bounds",
    [
        {"min_chars": 0, "max_chars": 40},
        {"min_chars": True, "max_chars": 40},
        {"min_chars": 7, "max_chars": False},
        {"min_chars": 41, "max_chars": 40},
        {"min_chars": "7", "max_chars": 40},
        {"min_chars": 7, "max_chars": None},
    ],
)
def test_invalid_bounds_fail_closed(bounds: dict[str, Any]) -> None:
    with pytest.raises(HeadShaError):
        normalize_head_sha(SHA40, **bounds)
    assert is_head_sha(SHA40, **bounds) is False
