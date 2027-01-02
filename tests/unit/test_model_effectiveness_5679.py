"""Per-model effectiveness vs burn (#5679): completion rate, tokens per finished
lane, quota drop, and OpenBot agent turns the lane ledger does not cover."""

from __future__ import annotations

import pytest

from staff import model_effectiveness as me
from staff import outcomes
from staff import store as store_mod


def _lane(**over: object) -> dict[str, object]:
    base: dict[str, object] = {
        "provider": "claude",
        "model": "opus-5",
        "exit_code": 0,
        "input_tokens": 100,
        "output_tokens": 50,
    }
    base.update(over)
    return base


def _turn(**over: object) -> dict[str, object]:
    base: dict[str, object] = {"model": "gpt-x", "completed": True, "input_tokens": 10, "output_tokens": 5}
    base.update(over)
    return base


@pytest.mark.unit
def test_report_counts_completion_tokens_per_finished_and_quota_drop() -> None:
    report = me.build_report(
        [
            _lane(),
            _lane(exit_code=1, input_tokens=300, output_tokens=0),
            _lane(model="haiku", total_tokens=30, input_tokens=None, output_tokens=None),
        ],
        [
            _turn(),
            _turn(completed=False, input_tokens=999, output_tokens=0),
        ],
        quota_snapshots=[
            {"provider": "claude", "remaining_fraction": 0.9, "captured_at": "2027-01-01T00:00:00Z"},
            {"provider": "claude", "remaining_fraction": 0.4, "captured_at": "2027-01-01T12:00:00Z"},
        ],
    )
    rows = {(r["provider"], r["model"]): r for r in report["rows"]}
    opus = rows[("claude", "opus-5")]
    assert opus["lanes"] == 2 and opus["lanes_finished"] == 1
    assert opus["completion_rate"] == pytest.approx(0.5)
    assert opus["openbot_turns"] == 0
    # tokens_per_finished_lane counts only finished lanes with known tokens.
    assert opus["tokens_per_finished_lane"] == pytest.approx(150.0)
    assert opus["tokens_total"] == 450
    assert opus["quota_drop"] == pytest.approx(0.5)
    openbot = rows[("openbot", "gpt-x")]
    assert openbot["openbot_turns"] == 2 and openbot["openbot_finished"] == 1
    assert openbot["completion_rate"] == pytest.approx(0.5)
    assert openbot["tokens_per_finished_lane"] == pytest.approx(15.0)
    assert openbot["quota_drop"] is None
    assert report["totals"]["lanes"] == 3 and report["totals"]["openbot_turns"] == 2


@pytest.mark.unit
def test_report_none_rates_without_denominator() -> None:
    report = me.build_report([_lane(exit_code=2, input_tokens=None, output_tokens=None)], [])
    row = report["rows"][0]
    assert row["completion_rate"] == 0.0
    assert row["tokens_per_finished_lane"] is None
    empty = me.build_report([], [])
    assert empty["rows"] == [] and empty["totals"]["completion_rate"] is None


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [
        _lane(exit_code=True),
        _lane(exit_code=0.5),
        _lane(input_tokens=-1),
        _lane(input_tokens=float("nan")),
        _lane(output_tokens=float("inf")),
        _lane(input_tokens="100"),
        _lane(provider=""),
        _lane(model=123),
        _lane(total_tokens=999),  # inconsistent with input+output
    ],
)
def test_lane_session_rejects_invalid(bad: dict[str, object]) -> None:
    with pytest.raises((TypeError, ValueError)):
        me.build_report([bad], [])


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad",
    [
        _turn(completed=1),
        _turn(completed="yes"),
        _turn(model=""),
        _turn(input_tokens=float("nan")),
        _turn(output_tokens=-3),
        _turn(provider=42),
    ],
)
def test_openbot_turn_rejects_invalid(bad: dict[str, object]) -> None:
    with pytest.raises((TypeError, ValueError)):
        me.build_report([], [bad])


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_snap",
    [
        {"provider": "claude", "remaining_fraction": True, "captured_at": "2027-01-01T00:00:00Z"},
        {"provider": "claude", "remaining_fraction": float("nan"), "captured_at": "2027-01-01T00:00:00Z"},
        {"provider": "claude", "remaining_fraction": 1.5, "captured_at": "2027-01-01T00:00:00Z"},
        {"provider": "claude", "remaining_fraction": 0.5, "captured_at": "not-a-date"},
    ],
)
def test_quota_snapshot_rejects_invalid(bad_snap: dict[str, object]) -> None:
    with pytest.raises((TypeError, ValueError)):
        me.build_report([], [], quota_snapshots=[bad_snap])


@pytest.mark.unit
def test_usage_grouped_by_model_and_outcomes_group_by_model(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = store_mod.RunStore(tmp_path / "runs.sqlite3")
    try:
        store.create_run(
            store_mod.RunRecord(
                id="a",
                role="r",
                provider="claude",
                model="opus-5",
                machine="m",
                repo="",
                target_kind="prompt",
                target_ref="",
                prompt="x",
                status="succeeded",
                input_tokens=100,
                output_tokens=10,
            )
        )
        store.create_run(
            store_mod.RunRecord(
                id="b",
                role="r",
                provider="claude",
                model=None,
                machine="m",
                repo="",
                target_kind="prompt",
                target_ref="",
                prompt="x",
                status="failed",
            )
        )
        by_model = {r["key"]: r for r in store.usage_by("model")}
        assert by_model["opus-5"]["runs"] == 1 and by_model["opus-5"]["input_tokens"] == 100
        assert by_model["unknown"]["runs"] == 1
        agg = outcomes.aggregate(store.list_runs(limit=10), {}, group_by="model")
        assert {r["key"] for r in agg["rows"]} == {"opus-5", "unknown"}
    finally:
        store.close()


@pytest.mark.unit
def test_report_from_runs_adapter() -> None:
    runs = [
        store_mod.RunRecord(
            id="a",
            role="r",
            provider="codex",
            model="gpt-x",
            machine="m",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="x",
            status="succeeded",
            input_tokens=7,
            output_tokens=3,
        )
    ]
    row = me.report_from_runs(runs)["rows"][0]
    assert row["provider"] == "codex" and row["tokens_per_finished_lane"] == pytest.approx(10.0)


@pytest.mark.unit
def test_report_from_runs_wires_quota_snapshots() -> None:
    """quota_drop must be reachable from report_from_runs, not only build_report."""
    runs = [
        store_mod.RunRecord(
            id="a",
            role="r",
            provider="codex",
            model="gpt-x",
            machine="m",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="x",
            status="succeeded",
            input_tokens=7,
            output_tokens=3,
        )
    ]
    report = me.report_from_runs(
        runs,
        quota_snapshots=[
            {"provider": "codex", "remaining_fraction": 0.9, "captured_at": "2027-01-01T00:00:00Z"},
            {"provider": "codex", "remaining_fraction": 0.4, "captured_at": "2027-01-01T12:00:00Z"},
        ],
    )
    assert report["rows"][0]["quota_drop"] == pytest.approx(0.5)


@pytest.mark.unit
def test_report_from_runs_defaults_to_node_quota_history(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        me,
        "quota_snapshots_from_sources",
        lambda: [
            {"provider": "codex", "remaining_fraction": 0.8, "captured_at": "2027-01-01T00:00:00Z"},
            {"provider": "codex", "remaining_fraction": 0.3, "captured_at": "2027-01-01T12:00:00Z"},
        ],
        raising=True,
    )
    runs = [
        store_mod.RunRecord(
            id="a",
            role="r",
            provider="codex",
            model="gpt-x",
            machine="m",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="x",
            status="succeeded",
            input_tokens=7,
            output_tokens=3,
        )
    ]
    assert me.report_from_runs(runs)["rows"][0]["quota_drop"] == pytest.approx(0.5)


@pytest.mark.unit
def test_quota_drop_compares_same_window_and_handles_resets() -> None:
    report = me.build_report(
        [_lane()],
        [],
        quota_snapshots=[
            {
                "provider": "claude",
                "window": "five_hour",
                "remaining_fraction": 0.95,
                "captured_at": "2027-01-01T00:00:00Z",
                "resets_at": "2027-01-01T05:00:00Z",
            },
            {
                "provider": "claude",
                "window": "seven_day",
                "remaining_fraction": 0.20,
                "captured_at": "2027-01-01T00:00:00Z",
                "resets_at": "2027-01-08T00:00:00Z",
            },
            {
                "provider": "claude",
                "window": "five_hour",
                "remaining_fraction": 0.60,
                "captured_at": "2027-01-01T01:00:00Z",
                "resets_at": "2027-01-01T05:00:00Z",
            },
            {
                "provider": "claude",
                "window": "seven_day",
                "remaining_fraction": 0.98,
                "captured_at": "2027-01-01T01:00:00Z",
                "resets_at": "2027-01-15T00:00:00Z",
            },
        ],
    )
    assert report["rows"][0]["quota_drop"] == pytest.approx(0.35)


@pytest.mark.unit
def test_quota_drop_same_window_reset_discards_prior_segment() -> None:
    """A reset inside one window restarts the segment; only the latest counts.

    Using a single window removes any other drop for ``max`` to fall back on,
    so an implementation that keeps pre-reset readings would report -0.5 here.
    """
    report = me.build_report(
        [_lane()],
        [],
        quota_snapshots=[
            {
                "provider": "claude",
                "window": "five_hour",
                "remaining_fraction": 0.1,
                "captured_at": "2027-01-01T00:00:00Z",
                "resets_at": "2027-01-01T05:00:00Z",
            },
            {
                "provider": "claude",
                "window": "five_hour",
                "remaining_fraction": 0.9,
                "captured_at": "2027-01-01T06:00:00Z",
                "resets_at": "2027-01-01T11:00:00Z",
            },
            {
                "provider": "claude",
                "window": "five_hour",
                "remaining_fraction": 0.6,
                "captured_at": "2027-01-01T07:00:00Z",
                "resets_at": "2027-01-01T11:00:00Z",
            },
        ],
    )
    assert report["rows"][0]["quota_drop"] == pytest.approx(0.3)


@pytest.mark.unit
@pytest.mark.parametrize(
    "resets_seconds",
    [(0, 0, 1), (0, 1, 1), (1, 0, 0)],
)
def test_quota_drop_ignores_resets_at_jitter(resets_seconds: tuple[int, int, int]) -> None:
    """One-second ``resets_at`` jitter inside one window is not a reset (#5690 review 6588981986)."""
    fractions = [0.90, 0.40, 0.39]
    captured = ["2027-01-01T00:00:00Z", "2027-01-01T01:00:00Z", "2027-01-01T02:00:00Z"]
    report = me.build_report(
        [_lane(provider="codex")],
        [],
        quota_snapshots=[
            {
                "provider": "codex",
                "window": "seven_day",
                "remaining_fraction": fraction,
                "captured_at": stamp,
                "resets_at": f"2027-01-08T00:00:0{second}Z",
            }
            for fraction, stamp, second in zip(fractions, captured, resets_seconds, strict=True)
        ],
    )
    assert report["rows"][0]["quota_drop"] == pytest.approx(0.51)


@pytest.mark.unit
def test_non_terminal_runs_do_not_count_as_failures() -> None:
    def _run(status: str) -> store_mod.RunRecord:
        return store_mod.RunRecord(
            id=status,
            role="r",
            provider="claude",
            model="m",
            machine="n",
            repo="",
            target_kind="prompt",
            target_ref="",
            prompt="p",
            status=status,
            input_tokens=1,
            output_tokens=1,
        )

    report = me.report_from_runs([_run("succeeded"), _run("running"), _run("queued")], quota_snapshots=[])
    assert report["rows"][0]["completion_rate"] == pytest.approx(1.0)
    assert report["totals"]["completion_rate"] == pytest.approx(1.0)


@pytest.mark.unit
def test_sources_reflect_actual_inputs(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    monkeypatch.delenv(me.OPENBOT_USAGE_ENV, raising=False)
    run = store_mod.RunRecord(
        id="a",
        role="r",
        provider="claude",
        model="m",
        machine="n",
        repo="",
        target_kind="prompt",
        target_ref="",
        prompt="p",
        status="succeeded",
    )
    assert me.report_from_runs([run], quota_snapshots=[])["sources"] == ["staff-runs"]
    assert me.build_report([], [])["sources"] == []
    turns_file = tmp_path / "turns.jsonl"  # type: ignore[operator]
    turns_file.write_text('{"model": "gpt-x", "completed": true}\n', encoding="utf-8")
    monkeypatch.setenv(me.OPENBOT_USAGE_ENV, str(turns_file))
    assert me.report_from_runs([run], quota_snapshots=[])["sources"] == ["staff-runs", "openbot"]


@pytest.mark.unit
def test_since_filters_openbot_turns_and_quota_readings(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> None:
    turns_file = tmp_path / "turns.jsonl"  # type: ignore[operator]
    turns_file.write_text(
        '{"model": "old", "completed": true, "timestamp": "2000-01-01T00:00:00Z"}\n'
        '{"model": "new", "completed": true, "timestamp": "2027-06-01T00:00:00Z"}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv(me.OPENBOT_USAGE_ENV, str(turns_file))
    run = store_mod.RunRecord(
        id="a",
        role="r",
        provider="claude",
        model="m",
        machine="n",
        repo="",
        target_kind="prompt",
        target_ref="",
        prompt="p",
        status="succeeded",
        created_at="2027-06-01T00:00:00Z",
    )
    report = me.report_from_runs(
        [run],
        since="2027-01-01",
        quota_snapshots=[
            {"provider": "claude", "remaining_fraction": 0.9, "captured_at": "2000-01-01T00:00:00Z"},
            {"provider": "claude", "remaining_fraction": 0.8, "captured_at": "2027-06-01T00:00:00Z"},
            {"provider": "claude", "remaining_fraction": 0.5, "captured_at": "2027-06-02T00:00:00Z"},
        ],
    )
    models = {r["model"] for r in report["rows"]}
    assert "old" not in models and "new" in models
    claude_row = next(r for r in report["rows"] if r["provider"] == "claude")
    assert claude_row["quota_drop"] == pytest.approx(0.3)


@pytest.mark.unit
def test_openbot_invalid_line_names_file_and_line(tmp_path: object) -> None:
    bad = tmp_path / "turns.jsonl"  # type: ignore[operator]
    bad.write_text('{"model": "ok", "completed": true}\n{broken json\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"turns\.jsonl:2"):
        me.openbot_turns_from_env({me.OPENBOT_USAGE_ENV: str(bad)})
    bad_completed = tmp_path / "turns2.jsonl"  # type: ignore[operator]
    bad_completed.write_text('{"model": "x", "completed": "yes"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"turns2\.jsonl:1"):
        me.openbot_turns_from_env({me.OPENBOT_USAGE_ENV: str(bad_completed)})


@pytest.mark.unit
def test_claude_quota_history_and_per_window_conversion(tmp_path: object) -> None:
    from datetime import UTC, datetime

    from staff import quota as quota_mod

    store = quota_mod.QuotaStore(tmp_path / "q.json")  # type: ignore[arg-type]
    store.record(
        quota_mod.QuotaSnapshot(
            "claude",
            datetime(2027, 1, 1, tzinfo=UTC),
            "t",
            (quota_mod.QuotaWindow("five_hour", 10.0), quota_mod.QuotaWindow("seven_day", 80.0)),
        )
    )
    store.record(
        quota_mod.QuotaSnapshot(
            "claude",
            datetime(2027, 1, 1, 6, tzinfo=UTC),
            "t",
            (quota_mod.QuotaWindow("five_hour", 40.0), quota_mod.QuotaWindow("seven_day", 85.0)),
        )
    )
    readings = me.quota_snapshots_from_sources(store=store, codex_dirs=[])
    report = me.build_report([_lane()], [], quota_snapshots=readings)
    assert report["rows"][0]["quota_drop"] == pytest.approx(0.30)
    assert {(r["provider"], r["window"]) for r in readings} == {("claude", "five_hour"), ("claude", "seven_day")}


@pytest.mark.unit
def test_codex_quota_history_collects_every_reading(tmp_path) -> None:
    import json

    from staff import quota as quota_mod

    log = tmp_path / "2027" / "01" / "01" / "rollout.jsonl"
    log.parent.mkdir(parents=True)
    lines = [
        {
            "timestamp": "2027-01-01T00:00:00Z",
            "payload": {"rate_limits": {"primary": {"used_percent": 10, "window_minutes": 300}}},
        },
        {
            "timestamp": "2027-01-01T06:00:00Z",
            "payload": {"rate_limits": {"primary": {"used_percent": 60, "window_minutes": 300}}},
        },
        {"not": "a quota line"},
    ]
    log.write_text("\n".join(json.dumps(x) for x in lines), encoding="utf-8")
    snaps = quota_mod.snapshots_from_codex_sessions([tmp_path])
    assert [s.peak().used_percent for s in snaps] == [10.0, 60.0]
