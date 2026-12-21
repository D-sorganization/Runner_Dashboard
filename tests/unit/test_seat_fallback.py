"""Seat fallback chains for board and panel (#3528)."""

from __future__ import annotations

import pytest
from staff.group_models import BOARD_SEATS
from staff.panel_models import PanelSpeaker
from staff.seat_fallback import (
    DEFAULT_SEAT_FALLBACK,
    FABLE_FALLBACK,
    run_turn_with_fallback,
    steps_for_board_seat,
    steps_for_speaker,
)


@pytest.mark.asyncio
async def test_fable_chain_order() -> None:
    speaker = PanelSpeaker(name="Fable", perspective="skeptic", provider="claude", model="claude-fable-5-2")
    steps = steps_for_speaker(speaker)
    assert [(s.provider, s.model) for s in steps][:5] == [
        ("claude", "claude-fable-5-2"),
        ("cursor-agent", "claude-fable-5-2-high"),
        ("codex", "gpt-6.2-sol"),
        ("antigravity", "gemini-4-carbon"),
        ("antigravity", "gemini-helium"),
    ]
    assert all(s.model != "claude-opus-5-5" for s in steps)


@pytest.mark.asyncio
async def test_run_turn_with_fallback_degrades_on_first_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    speaker = PanelSpeaker(name="Fable", perspective="x", provider="claude", model="claude-fable-5-2")
    calls: list[tuple[str, str | None]] = []

    async def fake_runner(sp: PanelSpeaker, _prompt: str, _tid: str, _mid: str | None) -> object:
        calls.append((sp.provider, sp.model))
        if (sp.provider, sp.model) in {
            ("claude", "claude-fable-5-2"),
            ("cursor-agent", "claude-fable-5-2-high"),
        }:
            from staff.panel_models import TurnOutcome

            return TurnOutcome(ok=False, error="quota")
        from staff.panel_models import TurnOutcome

        return TurnOutcome(ok=True, text="ok")

    monkeypatch.setattr(
        "staff.seat_fallback._usable",
        lambda p: p in {"claude", "cursor-agent", "codex", "antigravity"},
    )
    outcome = await run_turn_with_fallback(speaker, "hi", "t1", None, fake_runner)
    assert outcome.ok is True
    assert "degraded" in outcome.text
    assert calls[0] == ("claude", "claude-fable-5-2")
    assert ("claude", "claude-opus-5-5") not in calls
    assert ("codex", "gpt-6.2-sol") in calls
    assert "gpt-6.2-sol" in outcome.text


def test_fable_fallback_steps_build_real_adapter_commands() -> None:
    """Each Fable fallback must pass the real adapter allowlist, not a mocked runner (#4660)."""
    from staff.adapters import get_adapter

    for provider, model in FABLE_FALLBACK:
        adapter = get_adapter(provider)
        argv = adapter.build_command("ping", "/tmp/wt", model=model)
        if model is None or not adapter.models:
            continue
        assert model in adapter.models
        assert argv[argv.index("--model") + 1] == model


def test_board_fable_seat_fallback_never_uses_claude_opus() -> None:
    fable = next(s for s in BOARD_SEATS if s.name == "alpha")
    steps = steps_for_board_seat(fable)
    # Board O11(b) (Dieter 2026-12-20): a degraded seat never falls back to Claude Opus;
    # Alpha/Fable degrades Cursor Fable -> Codex -> Gemini, never agy Opus (#4494).
    assert [(s.provider, s.model) for s in steps] == [
        ("claude", "claude-fable-5-2"),
        ("cursor-agent", "claude-fable-5-2-high"),
        ("codex", "gpt-6.2-sol"),
        ("antigravity", "gemini-4-carbon"),
        ("antigravity", "gemini-helium"),
    ]
    assert FABLE_FALLBACK[1] == ("codex", "gpt-6.2-sol")


def test_no_seat_fallback_chain_uses_claude_opus() -> None:
    # O11(b): neither fallback chain may contain Claude Opus; any Claude-family
    # fallback step must be Fable (Dieter Dec 19 Fable-only rule for Board/Panels).
    for chain in (FABLE_FALLBACK, DEFAULT_SEAT_FALLBACK):
        assert ("claude", "claude-opus-5-5") not in chain
        for provider, model in chain:
            if provider == "claude":
                assert model is not None and "fable" in model
    for seat in BOARD_SEATS:
        assert all(s.model != "claude-opus-5-5" for s in steps_for_board_seat(seat))
