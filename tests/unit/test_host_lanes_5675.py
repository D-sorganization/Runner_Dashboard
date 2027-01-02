"""Lanes-by-model lane fields (#5675): carried only when explicitly present and valid."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

import fleet_status_cache as fsc

_NOW = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
_FRESH = "2026-12-22T11:59:30Z"


def _lane(session: str, machine: str | None, **extra: Any) -> dict[str, Any]:
    return {"session": session, "agent": "codex", "machine": machine, "repo": "Tools", "source": "hub", **extra}


def _build(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    from coordination.host_lanes import build_host_rows

    status = fsc.with_host_telemetry_freshness({"Desk": {"timestamp": _FRESH}}, now=_NOW)
    return build_host_rows(status, sessions, [], registry={"machines": []})


def _lanes(rows: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for host in rows["hosts"]:
        for repo in host["repos"]:
            out.extend(repo["lanes"])
    for repo in rows["unattributed"]["repos"]:
        out.extend(repo["lanes"])
    return out


def test_explicit_model_reasoning_effort_and_surface_are_carried() -> None:
    rows = _build(
        [
            _lane("a", "Desk", model=" gpt-6.1-sol ", reasoning="high", effort="medium", surface="host"),
            _lane("b", None, model="muse-ember-1.1", reasoning="low", surface="cloud"),
        ]
    )
    by_session = {lane["session"]: lane for lane in _lanes(rows)}
    assert by_session["a"]["model"] == "gpt-6.1-sol"
    assert by_session["a"]["reasoning"] == "high"
    assert by_session["a"]["effort"] == "medium"
    assert by_session["a"]["surface"] == "host"
    assert by_session["b"]["surface"] == "cloud"


def test_missing_or_invalid_values_are_none_never_guessed() -> None:
    rows = _build(
        [
            _lane("plain", "Desk"),
            _lane("bad", "Desk", model=True, reasoning=math.nan, effort=float("inf"), surface="moon"),
            _lane("wrong", "Desk", model=["x"], reasoning={"level": 1}, effort=3, surface=42),
            _lane("blank", "Desk", model="  ", reasoning="", effort=None, surface=" HOST "),
        ]
    )
    by_session = {lane["session"]: lane for lane in _lanes(rows)}
    for sid in ("plain", "bad", "wrong"):
        assert by_session[sid]["model"] is None, sid
        assert by_session[sid]["reasoning"] is None, sid
        assert by_session[sid]["effort"] is None, sid
    # Invalid explicit surface on a resolved host lane falls back to the factual host row.
    assert by_session["bad"]["surface"] == "host"
    assert by_session["wrong"]["surface"] == "host"
    assert by_session["plain"]["surface"] == "host"
    assert by_session["blank"]["model"] is None
    assert by_session["blank"]["surface"] == "host"


def test_staff_run_model_reaches_host_lanes_through_real_producer() -> None:
    from coordination.staff_view import _row, staff_run_as_session
    from staff.store import RunRecord

    run = RunRecord(
        id="r1",
        role="issue-worker",
        provider="claude",
        model="claude-sonnet-x",
        machine="Desk",
        repo="Tools",
        target_kind="issue",
        target_ref="1",
        prompt="p",
        status="running",
    )
    session = staff_run_as_session(_row(run.to_dict()))
    (lane,) = _lanes(_build([session]))
    assert lane["model"] == "claude-sonnet-x"
    assert lane["surface"] == "host"


def test_session_rows_carry_identity_only_when_recorded() -> None:
    from coordination.staff_view import _row, staff_run_as_session

    plain = _row({"id": "r0", "role": "worker", "provider": "claude", "model": None, "surface": "  "})
    assert not {"model", "reasoning", "effort", "surface"} & plain.keys()
    assert not {"model", "reasoning", "effort", "surface"} & staff_run_as_session(plain).keys()

    recorded = _row({"id": "r1", "role": "worker", "provider": "claude", "model": " claude-sonnet-x "})
    assert recorded["model"] == "claude-sonnet-x"
    assert "reasoning" not in recorded and "effort" not in recorded and "surface" not in recorded
    assert staff_run_as_session(recorded)["model"] == "claude-sonnet-x"


def test_hub_registration_accepts_and_carries_lane_identity() -> None:
    from coordination import hub_sessions
    from coordination.models import HubSessionRegisterBody
    from coordination.service import Caller, register_hub_session

    hub_sessions.reset_hub_sessions()
    body = HubSessionRegisterBody(
        session="sess-abc123",
        role="codex",
        provider="openai",
        machine="Desk",
        repo="Tools",
        model="gpt-x",
        reasoning="high",
        effort="medium",
        surface="cloud",
    )
    row = register_hub_session(body, Caller(label="test"))["session"]
    assert row["model"] == "gpt-x"
    assert row["reasoning"] == "high"
    assert row["effort"] == "medium"
    assert row["surface"] == "cloud"
    # A board row for the same session (no identity keys) gets them filled back.
    board_row = {"session": "sess-abc123", "agent": "codex", "machine": "Desk", "repo": "Tools", "source": "board"}
    (lane,) = _lanes(_build(hub_sessions.with_hub_machines([board_row])))
    assert lane["model"] == "gpt-x"
    assert lane["reasoning"] == "high"
    assert lane["surface"] == "cloud"


def test_hub_registration_rejects_invalid_surface() -> None:
    import pytest
    from coordination.models import HubSessionRegisterBody
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        HubSessionRegisterBody(session="s1", role="codex", provider="openai", machine="Desk", surface="moon")


def test_unattributed_lane_without_explicit_surface_has_no_surface() -> None:
    rows = _build([_lane("lost", "nowhere", model="grok-4.7-high", surface="moon")])
    (lane,) = _lanes(rows)
    assert lane["surface"] is None
    assert lane["model"] == "grok-4.7-high"
