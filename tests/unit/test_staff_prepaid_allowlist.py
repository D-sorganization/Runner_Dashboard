"""Flexible prepaid fixed-budget allowlist (issue #4991).

Prepaid providers are only dispatchable when an allowlist entry matches them
with a positive fixed daily budget. Exact ids win over glob patterns; a missing,
unreadable, malformed or non-positive entry fails closed.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from staff import prepaid_allowlist

pytestmark = pytest.mark.unit


def _write(tmp_path: Path, providers: object) -> Path:
    path = tmp_path / "allowlist.json"
    path.write_text(
        json.dumps({"schema_version": "staff-prepaid-allowlist.v1", "providers": providers}),
        encoding="utf-8",
    )
    return path


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    prepaid_allowlist.clear_allowlist_cache()
    yield
    prepaid_allowlist.clear_allowlist_cache()


def test_exact_entry_returns_fixed_budget(tmp_path: Path) -> None:
    path = _write(tmp_path, {"subq": {"usd_per_day": 5.0, "usd_per_run": 0.25}})
    allowance = prepaid_allowlist.allowance_for("subq", path=path)
    assert allowance is not None
    assert allowance.usd_per_day == 5.0
    assert allowance.usd_per_run == 0.25
    assert allowance.pattern == "subq"


def test_glob_pattern_matches_and_exact_wins(tmp_path: Path) -> None:
    path = _write(
        tmp_path,
        {
            "subq-*": {"usd_per_day": 1.0},
            "subq-pro": {"usd_per_day": 9.0},
        },
    )
    pro = prepaid_allowlist.allowance_for("subq-pro", path=path)
    assert pro is not None and pro.usd_per_day == 9.0
    other = prepaid_allowlist.allowance_for("subq-lite", path=path)
    assert other is not None and other.usd_per_day == 1.0


@pytest.mark.parametrize("providers", [{}, {"other": {"usd_per_day": 5.0}}])
def test_unlisted_provider_fails_closed(tmp_path: Path, providers: dict[str, object]) -> None:
    path = _write(tmp_path, providers)
    assert prepaid_allowlist.allowance_for("subq", path=path) is None
    ok, reason = prepaid_allowlist.check("subq", 0.0, path=path)
    assert not ok and "allowlist" in reason


@pytest.mark.parametrize("bad_budget", [0, -1, "lots", None, True])
def test_non_positive_or_invalid_budget_fails_closed(tmp_path: Path, bad_budget: object) -> None:
    path = _write(tmp_path, {"subq": {"usd_per_day": bad_budget}})
    assert prepaid_allowlist.allowance_for("subq", path=path) is None


def test_unreadable_or_malformed_file_fails_closed(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"
    assert prepaid_allowlist.allowance_for("subq", path=missing) is None

    garbage = tmp_path / "garbage.json"
    garbage.write_text("{not json", encoding="utf-8")
    assert prepaid_allowlist.allowance_for("subq", path=garbage) is None

    wrong = tmp_path / "wrong.json"
    wrong.write_text(json.dumps(["subq"]), encoding="utf-8")
    assert prepaid_allowlist.allowance_for("subq", path=wrong) is None


def test_check_enforces_daily_budget_and_reservation(tmp_path: Path) -> None:
    path = _write(tmp_path, {"subq": {"usd_per_day": 5.0, "usd_per_run": 1.0}})
    assert prepaid_allowlist.check("subq", 0.0, path=path)[0]
    ok, reason = prepaid_allowlist.check("subq", 4.5, path=path)
    assert not ok and "would exceed" in reason
    ok, reason = prepaid_allowlist.check("subq", 5.0, path=path)
    assert not ok and "reached" in reason


def test_env_override_selects_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _write(tmp_path, {"subq": {"usd_per_day": 2.0}})
    monkeypatch.setenv("STAFF_PREPAID_ALLOWLIST", str(path))
    assert prepaid_allowlist.allowance_for("subq").usd_per_day == 2.0  # type: ignore[union-attr]


def test_repo_config_ships_subq_allowance() -> None:
    allowance = prepaid_allowlist.allowance_for("subq")
    assert allowance is not None
    assert allowance.usd_per_day > 0
