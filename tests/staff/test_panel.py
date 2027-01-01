"""Expert panels (#1634, epic #1633): experts take turns for N rounds, then a moderator writes the consensus.

- Turns run one at a time and every prompt carries the whole discussion so far.
- A round in which every expert says ``STANCE: agree`` ends a debate early; a brainstorm always runs its rounds.
- A failed or timed-out turn is recorded as that expert's missed turn and the panel continues.
- The request contract rejects bad panels before anything runs.
"""

from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import ValidationError
from staff.chat_streaming import TurnStreamOutput
from staff.cli_projects import encode_project_name
from staff.conversations import get_conversation_store, reset_conversation_store
from staff.panel import (
    PanelSpeaker,
    TurnOutcome,
    default_turn_runner,
    estimate_panel_cost,
    panel_result,
    parse_stance,
    run_panel,
    start_panel_thread,
)
from staff.panel_models import PANEL_PRESETS, PanelCreateRequest
from staff.thread_bus import get_thread_bus, reset_thread_bus

EXPERTS = [
    {"name": "Ada", "perspective": "numerical methods"},
    {"name": "Brook", "perspective": "experimental physics"},
    {"name": "Cy", "perspective": "software architecture"},
]


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "staff_runs.sqlite3"))
    monkeypatch.setenv("STAFF_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    reset_conversation_store()
    reset_thread_bus()
    yield get_conversation_store()
    reset_conversation_store()
    reset_thread_bus()


def _request(**overrides: Any) -> PanelCreateRequest:
    data: dict[str, Any] = {"topic": "Should the solver use implicit time stepping?", "experts": EXPERTS, "rounds": 2}
    data.update(overrides)
    return PanelCreateRequest.model_validate(data)


class ScriptedRunner:
    """Answers each turn from a script keyed by (speaker, call index); records every prompt."""

    def __init__(self, stances: dict[str, list[str]] | None = None, fail: set[str] | None = None) -> None:
        self.stances = stances or {}
        self.fail = fail or set()
        self.calls: list[tuple[str, str]] = []

    async def __call__(self, speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        self.calls.append((speaker.name, prompt))
        if speaker.name in self.fail:
            raise RuntimeError("provider exploded")
        if speaker.name == "Moderator":
            return TurnOutcome(ok=True, text="**Consensus:** use implicit stepping.")
        turn = sum(1 for name, _ in self.calls if name == speaker.name) - 1
        script = self.stances.get(speaker.name, ["partly"])
        stance = script[min(turn, len(script) - 1)]
        return TurnOutcome(
            ok=True,
            text=f"{speaker.name} says point {turn}.\nSTANCE: {stance}\nPOSITION: {speaker.name} view {turn}",
        )


def _run(request: PanelCreateRequest, runner: Any, timeout: float = 5.0) -> str:
    thread = start_panel_thread(request, created_by="operator", store=get_conversation_store())
    asyncio.run(run_panel(thread.id, request, runner=runner, turn_timeout=timeout))
    return thread.id


# ── the rounds ──────────────────────────────────────────────────────────────
@pytest.mark.unit
def test_experts_take_turns_in_order_and_each_prompt_carries_the_discussion() -> None:
    runner = ScriptedRunner()
    thread_id = _run(_request(), runner)

    speakers = [name for name, _ in runner.calls]
    assert speakers == ["Ada", "Brook", "Cy", "Ada", "Brook", "Cy", "Moderator"]
    brook_round_2 = runner.calls[4][1]
    assert "Ada says point 0." in brook_round_2 and "Cy says point 0." in brook_round_2
    assert "Ada says point 1." in brook_round_2  # Ada already spoke this round
    assert "round 2 of 2" in brook_round_2
    assert "experimental physics" in brook_round_2 and "STANCE:" in brook_round_2

    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None
    assert (result["status"], result["rounds_used"], result["consensus"]) == ("complete", 2, False)
    assert [(t["round"], t["expert"], t["stance"]) for t in result["turns"]][:3] == [
        (1, "Ada", "partly"),
        (1, "Brook", "partly"),
        (1, "Cy", "partly"),
    ]
    assert result["synthesis"] == "**Consensus:** use implicit stepping."


@pytest.mark.unit
def test_a_unanimous_round_ends_a_debate_early() -> None:
    runner = ScriptedRunner({"Ada": ["agree"], "Brook": ["agree"], "Cy": ["agree"]})
    thread_id = _run(_request(rounds=4), runner)

    assert [name for name, _ in runner.calls] == ["Ada", "Brook", "Cy", "Moderator"]
    assert "reached consensus in round 1 of 4" in runner.calls[-1][1]
    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None and (result["rounds_used"], result["consensus"]) == (1, True)


@pytest.mark.unit
def test_a_brainstorm_runs_every_round() -> None:
    runner = ScriptedRunner({"Ada": ["agree"], "Brook": ["agree"], "Cy": ["agree"]})
    _run(_request(rounds=2, mode="brainstorm"), runner)
    assert len(runner.calls) == 7
    assert "build on" in runner.calls[0][1].lower()


@pytest.mark.unit
def test_a_failing_expert_is_recorded_and_the_panel_continues() -> None:
    runner = ScriptedRunner({"Ada": ["agree"], "Cy": ["agree"]}, fail={"Brook"})
    thread_id = _run(_request(rounds=1), runner)

    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None
    brook = next(t for t in result["turns"] if t["expert"] == "Brook")
    assert brook["status"] == "error" and brook["stance"] is None
    assert result["consensus"] is False  # a missed turn is not agreement
    assert result["synthesis"]


@pytest.mark.unit
def test_a_slow_turn_times_out_as_a_missed_turn() -> None:
    async def slow(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        if speaker.name == "Cy":
            await asyncio.sleep(5)
        return TurnOutcome(ok=True, text="ok\nSTANCE: agree\nPOSITION: fine")

    thread_id = _run(_request(rounds=1), slow, timeout=0.2)
    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None
    assert next(t for t in result["turns"] if t["expert"] == "Cy")["status"] == "timeout"


@pytest.mark.unit
def test_a_failed_moderator_still_completes_when_experts_spoke() -> None:
    """Issue #2899: expert turns are preserved; a moderator failure is surfaced on the synthesis message."""
    runner = ScriptedRunner(fail={"Moderator"})
    thread_id = _run(_request(rounds=1), runner)
    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None
    assert result["status"] == "complete"
    assert result["synthesis"] and "Moderator missed" in result["synthesis"]
    thread = get_conversation_store().get_thread(thread_id)
    assert thread is not None and thread.meta["panel"].get("synthesis_ok") is False


# ── stance parsing ──────────────────────────────────────────────────────────
@pytest.mark.unit
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("blah\nSTANCE: agree\nPOSITION: Implicit wins.", ("agree", "Implicit wins.")),
        ("**STANCE:** Partially\n**POSITION:** Depends on stiffness", ("partly", "Depends on stiffness")),
        ("stance: DISAGREE", ("disagree", None)),
        ("STANCE: agree\nlater\nSTANCE: disagree", ("disagree", None)),
        ("no markers at all", (None, None)),
        ("STANCE: maybe", (None, None)),
    ],
)
def test_parse_stance(text: str, expected: tuple[str | None, str | None]) -> None:
    assert parse_stance(text) == expected


# ── the request contract ────────────────────────────────────────────────────
@pytest.mark.unit
@pytest.mark.parametrize(
    "overrides",
    [
        {"experts": EXPERTS[:2]},
        {"experts": [*EXPERTS, {"name": "Di", "perspective": "x"}, {"name": "Ed", "perspective": "y"}]},
        {"experts": [*EXPERTS[:2], {"name": "ada", "perspective": "dup"}]},
        {"experts": [*EXPERTS[:2], {"name": "Moderator", "perspective": "reserved"}]},
        {"experts": [*EXPERTS[:2], {"name": "Cy", "perspective": "p", "provider": "no-such-cli"}]},
        {"rounds": 0},
        {"rounds": 7},
        {"topic": "   "},
        {"mode": "shouting"},
        {"surprise": True},
    ],
)
def test_bad_panels_are_rejected(overrides: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        _request(**overrides)


@pytest.mark.unit
def test_presets_are_valid_panels() -> None:
    assert PANEL_PRESETS
    for preset in PANEL_PRESETS:
        PanelCreateRequest.model_validate({"topic": "t", "experts": preset["experts"]})


# ── disabled seat providers (#4944) ─────────────────────────────────────────
def _codex_seat(**overrides: Any) -> dict[str, Any]:
    seat: dict[str, Any] = {
        "name": "Astra",
        "perspective": "architecture",
        "provider": "codex",
        "model": "gpt-6.2-astra",
    }
    seat.update(overrides)
    return seat


@pytest.mark.unit
def test_a_disabled_seat_provider_is_accepted_for_turn_time_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4944: panel start no longer rejects a seat or moderator whose provider is switched off here."""
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "codex")
    request = _request(
        experts=[*EXPERTS[:2], _codex_seat()],
        moderator_provider="codex",
    )
    assert request.experts[-1].provider == "codex" and request.moderator_provider == "codex"


@pytest.mark.unit
@pytest.mark.parametrize("seat", ["expert", "moderator"])
def test_the_verified_subscription_request_still_rejects_a_disabled_provider(
    monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    """#4223 x #4944: the opt-in path stays fail-closed -- a disabled seat or moderator rejects the request."""
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "codex")
    overrides: dict[str, Any] = {"require_verified_subscription": True}
    if seat == "expert":
        overrides["experts"] = [*EXPERTS[:2], _codex_seat()]
    else:
        overrides["moderator_provider"] = "codex"
    with pytest.raises(ValidationError, match="disabled on this node"):
        _request(**overrides)


@pytest.mark.unit
def test_a_disabled_seat_speaks_through_the_fallback_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    """#4944 first failing check: the seat pinned to a disabled provider is recorded on a live one."""
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "codex")
    seen: list[tuple[str, str]] = []

    class RecordingRunner(ScriptedRunner):
        async def __call__(self, speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
            seen.append((speaker.name, speaker.provider))
            return await super().__call__(speaker, prompt, thread_id, message_id)

    request = _request(rounds=1, experts=[*EXPERTS[:2], _codex_seat()])
    thread_id = _run(request, RecordingRunner())

    result = panel_result(get_conversation_store(), thread_id)
    assert result is not None and result["status"] == "complete"
    astra_providers = [provider for name, provider in seen if name == "Astra"]
    assert astra_providers and set(astra_providers) <= {"claude", "antigravity"}
    astra_turn = next(t for t in result["turns"] if t["expert"] == "Astra")
    assert astra_turn["status"] == "ok"
    assert "degraded to" in astra_turn["body_md"]


@pytest.mark.unit
def test_cost_grows_with_rounds_and_experts() -> None:
    small = estimate_panel_cost(_request(rounds=1))
    large = estimate_panel_cost(
        _request(rounds=6, experts=[*EXPERTS, {"name": "Di", "perspective": "operations"}]),
    )
    assert 0 < small.total_cost_usd < large.total_cost_usd
    assert set(large.cost_per_seat) == {"Ada", "Brook", "Cy", "Di", "Moderator"}


@pytest.mark.asyncio
async def test_default_turn_runner_message_id_none_publishes_no_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When message_id is None, default_turn_runner passes a null bus so no tokens stream."""
    mock_adapter = MagicMock()
    mock_adapter.chat_argv.return_value = ["dummy", "cmd"]
    mock_adapter.runtime_env.return_value = {}

    mock_proc = MagicMock()
    mock_proc.poll.return_value = 0

    passed_bus: Any = None

    async def fake_stream_turn_output(
        reader: Any, adapter: Any, bus: Any, thread_id: str, placeholder_id: str
    ) -> TurnStreamOutput:
        nonlocal passed_bus
        passed_bus = bus
        return TurnStreamOutput(
            stdout_lines=["All good\n"],
            stderr_lines=[],
            returncode=0,
            json_lines=False,
        )

    monkeypatch.setattr("staff.panel.get_adapter", lambda _prov: mock_adapter)
    spawned: list[list[str]] = []

    def fake_spawn(**kw: Any) -> Any:
        spawned.append(list(kw["cmd"]))
        return mock_proc

    monkeypatch.setattr("staff.panel.spawn_cli_process", fake_spawn)
    monkeypatch.setattr("staff.panel.stream_turn_output", fake_stream_turn_output)

    speaker = PanelSpeaker(name="Ada", perspective="numerical methods", provider="claude", model="opus-5")
    real_bus = get_thread_bus()
    real_bus_mock = AsyncMock()
    monkeypatch.setattr(real_bus, "publish_token", real_bus_mock)

    outcome = await default_turn_runner(speaker, "prompt", "thread-1", None)
    assert outcome.ok is True
    assert outcome.text == "All good"
    assert passed_bus is not real_bus
    # Calling publish_token on the passed null bus must not raise and does nothing
    await passed_bus.publish_token("thread-1", "", "token")
    real_bus_mock.assert_not_called()

    # When message_id is provided, real bus is passed
    await default_turn_runner(speaker, "prompt", "thread-1", "msg-123")
    assert passed_bus is real_bus
    # The silent path spawns exactly the same CLI argv as the streaming panel path.
    assert len(spawned) == 2 and spawned[0] == spawned[1]


@pytest.mark.asyncio
async def test_default_turn_runner_uses_git_panel_scratch_and_panel_turn_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Issue #2899: panel seats run in git-initialised scratch dirs with STAFF_PANEL_TURN=1."""
    mock_adapter = MagicMock()
    mock_adapter.chat_argv.return_value = ["dummy", "cmd"]
    mock_adapter.runtime_env.return_value = {}

    mock_proc = MagicMock()
    mock_proc.poll.return_value = 0
    captured: list[tuple[str, dict[str, str]]] = []

    def fake_spawn(**kw: Any) -> Any:
        captured.append((kw["cwd"], dict(kw["env"])))
        assert (Path(kw["cwd"]) / ".git").exists()
        return mock_proc

    async def fake_stream_turn_output(*_args: Any, **_kwargs: Any) -> TurnStreamOutput:
        return TurnStreamOutput(stdout_lines=["ok\nSTANCE: agree\nPOSITION: fine\n"], returncode=0, json_lines=False)

    monkeypatch.setattr("staff.panel.get_adapter", lambda _prov: mock_adapter)
    monkeypatch.setattr("staff.panel.spawn_cli_process", fake_spawn)
    monkeypatch.setattr("staff.panel.stream_turn_output", fake_stream_turn_output)

    speaker = PanelSpeaker(name="Ada", perspective="numerical methods", provider="claude", model="opus-5")
    outcome = await default_turn_runner(speaker, "prompt", "thread-1", None)
    assert outcome.ok is True
    assert captured
    cwd, env = captured[0]
    assert "staff_panel_" in cwd
    assert env.get("STAFF_PANEL_TURN") == "1"


@pytest.mark.asyncio
async def test_default_turn_runner_treats_hook_error_text_as_seat_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #2899: a stop-hook failure must never be stored as the seat's answer."""
    mock_adapter = MagicMock()
    mock_adapter.chat_argv.return_value = ["dummy", "cmd"]
    mock_adapter.runtime_env.return_value = {}

    mock_proc = MagicMock()
    mock_proc.poll.return_value = 0

    hook_text = "trusted_agent_hook.py: can't discover a git worktree for this session"

    async def fake_stream_turn_output(*_args: Any, **_kwargs: Any) -> TurnStreamOutput:
        return TurnStreamOutput(stdout_lines=[hook_text], returncode=0, json_lines=False)

    monkeypatch.setattr("staff.panel.get_adapter", lambda _prov: mock_adapter)
    monkeypatch.setattr("staff.panel.spawn_cli_process", lambda **_kw: mock_proc)
    monkeypatch.setattr("staff.panel.stream_turn_output", fake_stream_turn_output)

    speaker = PanelSpeaker(name="Ada", perspective="numerical methods", provider="claude", model="opus-5")
    outcome = await default_turn_runner(speaker, "prompt", "thread-1", None)
    assert outcome.ok is False
    assert outcome.text == ""
    assert outcome.error and "stop-hook" in outcome.error.lower()


@pytest.mark.unit
def test_panel_moderator_synthesis_after_hook_error_seat() -> None:
    """Issue #2899: one hook-broken seat is a missed turn; the Moderator still synthesises."""

    class HookFailRunner(ScriptedRunner):
        async def __call__(self, speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
            if speaker.name == "Brook":
                return TurnOutcome(ok=False, error="provider stop-hook error: can't discover a git worktree")
            return await super().__call__(speaker, prompt, thread_id, message_id)

    thread_id = _run(_request(rounds=1), HookFailRunner())
    res = panel_result(get_conversation_store(), thread_id)
    assert res is not None
    assert res["status"] == "complete"
    assert res["synthesis"]
    brook = next(t for t in res["turns"] if t["expert"] == "Brook")
    assert brook["status"] == "error"
    assert "stop-hook" in (brook["error"] or "").lower()


@pytest.mark.asyncio
async def test_default_turn_runner_refuses_a_disabled_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """STAFF_DISABLED_PROVIDERS (#1597) holds on panel and Board seat turns too: no CLI is spawned."""
    spawned: list[Any] = []
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "gemini")
    monkeypatch.setattr("staff.panel.spawn_cli_process", lambda **kw: spawned.append(kw))

    speaker = PanelSpeaker(name="Gem", perspective="p", provider="gemini")
    outcome = await default_turn_runner(speaker, "prompt", "thread-1", None)

    assert outcome.ok is False
    assert "STAFF_DISABLED_PROVIDERS" in (outcome.error or "")
    assert spawned == []


@pytest.mark.asyncio
async def test_default_turn_runner_removes_project_folder_on_success_and_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #1683: default_turn_runner removes <CLAUDE_CONFIG_DIR>/projects/<encoded cwd> on success and failure."""
    cfg_dir = tmp_path / "cfg"
    projects_dir = cfg_dir / "projects"
    projects_dir.mkdir(parents=True, exist_ok=True)

    fake_temp = tmp_path / "tmp"
    fake_temp.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(fake_temp))

    mock_adapter = MagicMock()
    mock_adapter.chat_argv.return_value = ["dummy", "cmd"]
    mock_adapter.runtime_env.return_value = {"CLAUDE_CONFIG_DIR": str(cfg_dir)}

    mock_proc = MagicMock()
    mock_proc.poll.return_value = 0

    captured_cwds: list[str] = []

    def fake_spawn(**kw: Any) -> Any:
        cwd = kw["cwd"]
        captured_cwds.append(cwd)
        proj_dir = projects_dir / encode_project_name(cwd)
        proj_dir.mkdir(parents=True, exist_ok=True)
        return mock_proc

    turn_output = TurnStreamOutput(
        stdout_lines=["All good\n"],
        stderr_lines=[],
        returncode=0,
        json_lines=False,
    )

    async def fake_stream_turn_output(*_args: Any, **_kwargs: Any) -> TurnStreamOutput:
        return turn_output

    monkeypatch.setattr("staff.panel.get_adapter", lambda _prov: mock_adapter)
    monkeypatch.setattr("staff.panel.spawn_cli_process", fake_spawn)
    monkeypatch.setattr("staff.panel.stream_turn_output", fake_stream_turn_output)

    speaker = PanelSpeaker(name="Ada", perspective="numerical methods", provider="claude", model="opus-5")

    # Success turn
    outcome_ok = await default_turn_runner(speaker, "prompt", "thread-1", None)
    assert outcome_ok.ok is True
    assert len(captured_cwds) == 1
    first_scratch = captured_cwds[0]
    first_proj = projects_dir / encode_project_name(first_scratch)
    assert not first_proj.exists()
    assert not Path(first_scratch).exists()

    # Failing turn
    turn_output = TurnStreamOutput(
        stdout_lines=[],
        stderr_lines=["turn crashed\n"],
        returncode=1,
        json_lines=False,
    )
    outcome_fail = await default_turn_runner(speaker, "prompt", "thread-1", None)
    assert outcome_fail.ok is False
    assert len(captured_cwds) == 2
    second_scratch = captured_cwds[1]
    second_proj = projects_dir / encode_project_name(second_scratch)
    assert not second_proj.exists()
    assert not Path(second_scratch).exists()


@pytest.mark.unit
def test_run_panel_sweeps_stale_panel_projects_off_the_critical_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """#1683: the pre-panel sweep runs in the background and a problem there never fails a panel."""
    swept = threading.Event()

    def fake_sweep(env: Any) -> list[str]:
        assert "PATH" in env or env == {} or isinstance(env, dict)
        swept.set()
        return []

    monkeypatch.setattr("staff.panel.cli_projects.sweep_stale_panel_projects", fake_sweep)
    runner = ScriptedRunner()
    _run(_request(rounds=1), runner)
    assert swept.wait(5)

    exploded = threading.Event()

    def exploding_sweep(_env: Any) -> list[str]:
        exploded.set()
        raise RuntimeError("simulated disk error during sweep")

    monkeypatch.setattr("staff.panel.cli_projects.sweep_stale_panel_projects", exploding_sweep)
    thread_id = _run(_request(rounds=1), runner)
    assert exploded.wait(5)
    res = panel_result(get_conversation_store(), thread_id)
    assert res is not None and res["status"] == "complete"


@pytest.mark.unit
def test_a_blocked_sweep_never_delays_a_panel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression (Windows hang after #1685): run_panel must not await the sweep.

    Awaiting it handed control back to the event loop, and a short-lived loop (TestClient without a
    context manager) then abandoned the panel task, which never finished.
    """
    release = threading.Event()

    def blocked_sweep(_env: Any) -> list[str]:
        release.wait(10)
        return []

    monkeypatch.setattr("staff.panel.cli_projects.sweep_stale_panel_projects", blocked_sweep)
    try:
        started = time.monotonic()
        thread_id = _run(_request(rounds=1), ScriptedRunner(), timeout=5.0)
        assert time.monotonic() - started < 3.0, "run_panel waited for the sweep"
        res = panel_result(get_conversation_store(), thread_id)
        assert res is not None and res["status"] == "complete"
    finally:
        release.set()


@pytest.mark.unit
@pytest.mark.parametrize("case", ["outside", "traversal", "link", "type", "suffix", "size", "count", "unset"])
def test_panel_image_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    monkeypatch.setenv("STAFF_PANEL_IMAGE_DIR", str(root))
    path = root / "photo.png"
    path.write_bytes((Path(__file__).parents[2] / "frontend/public/icons/icon-180.png").read_bytes())
    outside = tmp_path / "outside.png"
    outside.write_bytes(path.read_bytes())
    if case == "outside":
        path = outside
    elif case == "traversal":
        path = root / ".." / outside.name
    elif case == "link":
        path = root / "link.png"
        try:
            path.symlink_to(outside)
        except OSError:
            pytest.skip("symlink privileges unavailable")
    elif case == "type":
        path.write_bytes(b"GIF89a")
    elif case == "suffix":
        path = path.rename(root / "image.txt")
    elif case == "size":
        with path.open("ab") as stream:
            stream.truncate(5 * 1024**2 + 1)
    elif case == "unset":
        monkeypatch.delenv("STAFF_PANEL_IMAGE_DIR")
    with pytest.raises(ValidationError, match="panel image|at most 4"):
        _request(images=[str(path)] * (5 if case == "count" else 1))


@pytest.mark.unit
def test_panel_image_delivery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.adapters import get_adapter

    monkeypatch.setenv("STAFF_PANEL_IMAGE_DIR", str(tmp_path))
    monkeypatch.setattr("provider_switch.is_disabled", lambda _: False)
    paths = [tmp_path / "sample.png", tmp_path / "sample.jpeg"]
    paths[0].write_bytes((Path(__file__).parents[2] / "frontend/public/icons/icon-180.png").read_bytes())
    paths[1].write_bytes(_grey_jpeg())
    providers = ["codex", "claude", "deepseek-api"]
    request = _request(
        experts=[dict(e, provider=p) for e, p in zip(EXPERTS, providers, strict=True)],
        images=list(map(str, paths)),
        rounds=1,
        confirm_cost=True,
    )
    expected = [p.read_bytes() for p in paths]
    paths[0].write_bytes(b"replaced after admission")
    commands: list[list[str]] = []

    def spawn(**kw: Any) -> Any:
        cmd = kw["cmd"]
        commands.append(cmd)
        if "--image" in cmd:
            assert [Path(cmd[i + 1]).read_bytes() for i, a in enumerate(cmd) if a == "--image"] == expected
        return MagicMock()

    monkeypatch.setattr("staff.panel.spawn_cli_process", spawn)
    monkeypatch.setattr(
        "staff.panel.stream_turn_output",
        AsyncMock(return_value=TurnStreamOutput(stdout_lines=["good"], returncode=0, json_lines=False)),
    )
    monkeypatch.setattr(type(get_adapter("claude")), "runtime_env", lambda _: {})
    thread_id = _run(request, default_turn_runner)
    result = panel_result(get_conversation_store(), thread_id)
    assert result
    assert [t["image_status"] for t in result["turns"]] == ["attached", "attached", "excluded"]
    codex, claude, deepseek, _ = commands
    assert codex.count("--image") == 2
    allowed_tools = claude[claude.index("--allowedTools") + 1]
    assert "Read" not in allowed_tools.split(",")
    assert "image-1.png" in allowed_tools and "image-2.jpeg" in allowed_tools
    assert all(t.startswith("Read(") and t.endswith(")") for t in allowed_tools.split(","))
    assert "image-1.png" in claude[2] and "image-2.jpeg" in claude[2]
    assert "--image" not in deepseek and "image-1.png" not in str(deepseek)
    assert str(paths[0]) not in str(result)


def _grey_jpeg() -> bytes:
    """Construct a single grey block with one-symbol DC and AC Huffman tables."""

    def segment(marker: int, payload: bytes) -> bytes:
        return bytes([255, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload

    quantization = segment(0xDB, bytes([0]) + bytes([1]) * 64)
    frame = segment(0xC0, bytes([8, 0, 8, 0, 8, 1, 1, 17, 0]))
    tables = b"".join(segment(0xC4, bytes([table, 1]) + bytes(16)) for table in (0, 16))
    scan = segment(0xDA, bytes([1, 1, 0, 0, 63, 0]))
    return b"\xff\xd8" + quantization + frame + tables + scan + b"\x3f\xff\xd9"


@pytest.mark.unit
@pytest.mark.parametrize("suffix", [".jpg", ".png"])
def test_truncated_panel_image_is_rejected(suffix: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_PANEL_IMAGE_DIR", str(tmp_path))
    path = tmp_path / ("sample" + suffix)
    data = (
        _grey_jpeg()
        if suffix == ".jpg"
        else (Path(__file__).parents[2] / "frontend/public/icons/icon-180.png").read_bytes()
    )
    path.write_bytes(data[:-1])
    with pytest.raises(ValidationError, match="invalid panel image"):
        _request(images=[path.name])


@pytest.mark.unit
def test_panel_fallback_rechecks_image_support(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.seat_fallback import FallbackStep

    monkeypatch.setenv("STAFF_PANEL_IMAGE_DIR", str(tmp_path))
    (tmp_path / "sample.jpg").write_bytes(_grey_jpeg())
    chain = (FallbackStep("claude", None), FallbackStep("deepseek-api", None))
    monkeypatch.setattr("staff.seat_fallback.steps_for_speaker", lambda _: chain)
    seen: list[tuple[str, int]] = []

    async def runner(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str | None) -> TurnOutcome:
        seen.append((speaker.provider, len(speaker.images)))
        return TurnOutcome(ok=speaker.provider == "deepseek-api", text="ok")

    thread_id = _run(_request(images=["sample.jpg"], rounds=1), runner)
    result = panel_result(get_conversation_store(), thread_id)
    assert result and all(t["image_status"] == "excluded" for t in result["turns"])
    assert seen[:6] == [("claude", 1), ("deepseek-api", 0)] * 3
