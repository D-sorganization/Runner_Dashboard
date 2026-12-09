"""Off-peak cost-aware provider ranking for staff scheduler runs (#5041).

WP5: the scheduler can reorder a role's failover chain so that off-peak-
eligible providers (Ollama Cloud, DeepSeek, Qwen) are tried first when the
local time is in the off-peak window. During business hours the chain is left
untouched so existing behaviour is unchanged.

Design by Contract:
  - ``is_off_peak`` asserts the input is timezone-aware.
  - ``promote_off_peak_providers`` returns a new tuple and never mutates the
    input chain.
Law of Demeter: callers pass a :class:`datetime.datetime` and receive a
rank or a reordered tuple; no nested state is consulted.
"""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from staff.provider_failover_config import FailoverStep

#: Staff adapter ids that are cheaper (or free) enough during off-peak hours
#: to deserve scheduler preference. "ollama" here covers both local and
#: cloud-served Ollama models (the adapter's default model carries the
#: ``:cloud`` suffix).
OFF_PEAK_PROVIDERS: frozenset[str] = frozenset({"ollama", "deepseek-api", "qwen"})

#: Off-peak window in America/Los_Angeles: 22:00-06:00 on weekdays, all day
#: Saturday and Sunday. Boundaries are half-open: 22:00 inclusive, 06:00
#: exclusive.
DEFAULT_TZ = ZoneInfo("America/Los_Angeles")
OFF_PEAK_START_HOUR = 22
OFF_PEAK_END_HOUR = 6


def is_off_peak(when: datetime, tz: ZoneInfo = DEFAULT_TZ) -> bool:
    """Return True when ``when`` falls in the configured off-peak window.

    Pre: ``when`` is timezone-aware. Naive datetimes raise AssertionError.
    Post: returns True for weekday 22:00-06:00 (inclusive start, exclusive
    end) and all weekend hours; False otherwise.
    """
    assert when.tzinfo is not None, "off-peak check requires a timezone-aware datetime"
    local = when.astimezone(tz)
    weekday = local.weekday()
    if weekday >= 5:  # Saturday or Sunday
        return True
    hour = local.hour
    # Overnight interval 22:00 -> 06:00.
    return hour >= OFF_PEAK_START_HOUR or hour < OFF_PEAK_END_HOUR


def off_peak_cost_rank(provider: str, when: datetime, tz: ZoneInfo = DEFAULT_TZ) -> int:
    """Return a sort rank where eligible providers are cheaper off-peak.

    Lower numbers sort earlier. Eligible providers receive rank 0 during
    off-peak and rank 1 at all other times. Ineligible providers always
    receive rank 1, so their relative order is preserved by stable sorting.
    """
    if provider in OFF_PEAK_PROVIDERS and is_off_peak(when, tz):
        return 0
    return 1


def promote_off_peak_providers(
    chain: tuple[FailoverStep, ...] | list[FailoverStep],
    when: datetime,
    tz: ZoneInfo = DEFAULT_TZ,
) -> tuple[FailoverStep, ...]:
    """Return a chain with off-peak-eligible providers moved to the front.

    Pre: ``chain`` is an iterable of :class:`FailoverStep`.
    Post: during off-peak the returned tuple starts with all eligible steps
    in their original order, followed by the remaining steps in their original
    order. At all other times the original order is returned unchanged.
    """
    steps = tuple(chain)
    if not is_off_peak(when, tz):
        return steps
    eligible = tuple(s for s in steps if s.provider in OFF_PEAK_PROVIDERS)
    ineligible = tuple(s for s in steps if s.provider not in OFF_PEAK_PROVIDERS)
    return eligible + ineligible
