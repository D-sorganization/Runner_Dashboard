"""Timing budget for the hermetic Staff Console e2e suite (#4958).

The suite grants its one CI retry only after a Chromium net::ERR_NETWORK_CHANGED
abort (#3861), so an assertion that merely needs a little more time is terminal:
it turns the required `Staff Console e2e (fake providers)` check red and, through
`frontend-required`, the PR with it.

Observed on the self-hosted browser runner (41 sequential tests, one worker):
the slowest passing test used 32.1s of a 45s per-test ceiling, and four
different tests tripped the 10s expect ceiling in three consecutive runs. The
budget below is what those round trips actually need on a contended runner.
"""

from __future__ import annotations

import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
_STAFF_PLAYWRIGHT_CONFIG = _REPO / "tests" / "e2e" / "staff" / "playwright.config.ts"

# The per-test ceiling sits at two spaces of indentation; the webServer entries
# (`timeout: 90_000`) are nested deeper, so anchoring here keeps them out.
_TEST_TIMEOUT = re.compile(r"^  timeout: (\d+)(?:_(\d{3}))?,\s*$", re.MULTILINE)
_EXPECT_TIMEOUT = re.compile(r"expect: \{ timeout: (\d+)(?:_(\d{3}))? \}")


def _milliseconds(pattern: re.Pattern[str], text: str) -> int:
    match = pattern.search(text)
    assert match, f"{pattern.pattern!r} not found in tests/e2e/staff/playwright.config.ts"
    digits, group = match.groups()
    return int(digits) * 1000 + int(group or "0")


def _config() -> str:
    return _STAFF_PLAYWRIGHT_CONFIG.read_text(encoding="utf-8")


def test_expect_budget_covers_a_contended_provider_round_trip() -> None:
    """A fake-provider reply plus its render must be allowed to outlast a loaded runner."""
    assert _milliseconds(_EXPECT_TIMEOUT, _config()) >= 30_000, (
        "expect.timeout must be at least 30s: the suite already had tests trip a 10s "
        "ceiling on the shared runner, and #3861 denies them a retry"
    )


def test_per_test_budget_leaves_headroom_over_the_expect_budget() -> None:
    """A slower expect ceiling must not convert expect flakes into test-timeout flakes."""
    expect_timeout = _milliseconds(_EXPECT_TIMEOUT, _config())
    test_timeout = _milliseconds(_TEST_TIMEOUT, _config())
    assert test_timeout >= 3 * expect_timeout, (
        f"timeout {test_timeout}ms leaves fewer than three sequential expect waits "
        f"({expect_timeout}ms each) of headroom"
    )
