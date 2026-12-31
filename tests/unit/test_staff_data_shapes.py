"""Local staff view data, with no running panel, host sampling, or dispatch."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest
from pydantic import ValidationError
from staff.conversation_models import CreateThreadRequest, ThreadRecord
from staff.models_insights import StaffKnowledgeSearchResponse
from staff.panel_models import PanelCreateRequest, PanelSpeaker

from staff import panel_prompts, resource_admission, thread_helpers

pytestmark = pytest.mark.unit


def test_replay_is_thread_local_and_uses_a_placeholder_only_until_the_reply_exists() -> None:
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("CREATE TABLE messages (id, thread_id, seq, idempotency_key, created_at, author_kind)")
        db.executemany(
            "INSERT INTO messages VALUES (?, ?, ?, ?, '2030-01-01', ?)",
            [("m1", "a", 1, "same", "user"), ("m2", "b", 1, "same", "user"), ("m3", "b", 2, None, "role")],
        )
        assert thread_helpers.find_idempotent_reply(db, "a", "missing") is None
        pending = thread_helpers.find_idempotent_reply(db, "a", " same ")
        assert pending is not None and pending[0]["id"] == "m1"
        assert (pending[1]["id"], pending[1]["thread_id"], pending[1]["delivery"]) == ("pending_m1", "a", "pending")
        db.execute("INSERT INTO messages VALUES ('m4', 'a', 2, NULL, '2030-01-02', 'role')")
        replay = thread_helpers.find_idempotent_reply(db, "a", "same")
        assert replay is not None and replay[1]["id"] == "m4"


def test_inbox_includes_unread_or_proposed_and_ignores_unread_for_another_reader() -> None:
    store = Mock()
    store.list_threads.return_value = [
        ThreadRecord("a", "Unread", unread_counters={"reader": 2}),
        ThreadRecord("b", "Proposal"),
        ThreadRecord("c", "Quiet", unread_counters={"other": 1}),
    ]
    store.list_proposals.side_effect = [[], [object()], []]
    items = thread_helpers.collect_inbox_items(store, "reader")
    store.list_threads.assert_called_once_with(status="open", limit=200)
    assert store.list_proposals.call_args_list == [
        call(thread_id=tid, state="proposed", limit=10) for tid in ("a", "b", "c")
    ]
    assert [(r["id"], r["caller_unread_count"], r["pending_proposals_count"]) for r in items] == [
        ("a", 2, 0),
        ("b", 0, 1),
    ]


def test_thread_defaults_keep_request_participants_intact() -> None:
    body = CreateThreadRequest(role="demo", participants=["reader"], no_auto_reply=True)
    assert thread_helpers.shape_new_thread(body, "reader") == (
        "Conversation with Demo",
        "direct",
        ["reader", "demo"],
        {"no_auto_reply": True},
    )
    assert body.participants == ["reader"]


def test_transcript_truncates_each_success_individually_and_omits_failed_turn_text() -> None:
    request = PanelCreateRequest.model_validate(
        {
            "topic": "Example",
            "mode": "brainstorm",
            "rounds": 2,
            "experts": [{"name": name, "perspective": "sample"} for name in ("A", "B", "C")],
        }
    )
    exact = "x" * panel_prompts.TURN_EXCERPT_CHARS
    turns = [
        {"round": 1, "expert": "A", "status": "ok", "text": exact},
        {"round": 1, "expert": "B", "status": "timeout", "text": "discarded draft"},
        {"round": 2, "expert": "A", "status": "ok", "text": exact + "overflow"},
    ]
    prompt = panel_prompts.build_turn_prompt(request, PanelSpeaker("C", "sample", "claude"), 2, turns)
    assert f"{exact}\n\n### Round 1 — B\n[missed turn: timeout]" in prompt
    assert f"### Round 2 — A\n{exact} [...]" in prompt
    assert "overflow" not in prompt and "discarded draft" not in prompt
    tally = panel_prompts.compute_tally(["A", "B", "C"], turns, quorum=2)
    synthesis = panel_prompts.build_synthesis_prompt(request, turns, rounds_used=2, consensus=False, tally=tally)
    assert "1 of 3 seats participated" in synthesis and "Quorum (2 seats) was NOT met" in synthesis
    assert "B abstained: timeout" in synthesis and "C abstained: no turn recorded" in synthesis
    assert "discarded draft" not in synthesis and "**Top ideas**" in synthesis


@pytest.mark.parametrize(("raw", "parsed"), [(" ", 5.0), ("bad", 5.0), ("-2", 5.0), (" 2.5 ", 2.5)])
def test_numeric_setting_requires_a_positive_number(monkeypatch: pytest.MonkeyPatch, raw: str, parsed: float) -> None:
    monkeypatch.setenv("EXAMPLE_READING", raw)
    assert resource_admission._env_threshold("EXAMPLE_READING", 5.0) == parsed


def test_resource_view_preserves_a_nested_zero_and_degrades_each_source_independently(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    host, io = Mock(), Mock()
    monkeypatch.setattr(resource_admission, "psutil", host)
    monkeypatch.setattr(resource_admission, "system_utils", io)
    host.cpu_percent.side_effect = [12.346, OSError(), 1]
    host.virtual_memory.side_effect = [OSError(), SimpleNamespace(percent=42.341), SimpleNamespace(percent=2)]
    io.get_io_pressure_snapshot.side_effect = [
        {"full": {"avg10": 0}, "full_avg10": 9},
        {"full_avg10": "3.456"},
        OSError(),
    ]
    first, second, third = [resource_admission.sample_dispatch_resources().to_dict() for _ in range(3)]
    assert first == {"cpu_percent": 12.35, "mem_percent": 0.0, "io_pressure_full_avg10": 0.0}
    assert second == {"cpu_percent": 0.0, "mem_percent": 42.34, "io_pressure_full_avg10": 3.46}
    assert third == {"cpu_percent": 1.0, "mem_percent": 2.0, "io_pressure_full_avg10": 0.0}


@pytest.mark.parametrize("snapshot", [None, {}, {"full": {"avg10": None}}])
def test_absent_pressure_reading_has_a_numeric_default(snapshot: dict[str, object] | None) -> None:
    assert resource_admission._extract_io_pressure_avg10(snapshot) == 0.0


def test_knowledge_passages_preserve_extension_fields_and_require_citations() -> None:
    passage = {
        "repo": "demo",
        "source": "guide.md",
        "anchor": "intro",
        "title": "Guide",
        "text": "Sample",
        "commit": "abc",
        "content_hash": "example",
        "status": "current",
        "authority": "published",
        "score": 0,
        "citation": "demo:guide.md",
        "page": 2,
    }
    payload = {"pack_id": "pack", "query": "sample", "count": 1, "passages": [passage], "next_page": 3}
    result = StaffKnowledgeSearchResponse.model_validate(payload)
    assert result.model_dump(exclude_none=True) == payload
    del passage["citation"]
    with pytest.raises(ValidationError) as error:
        StaffKnowledgeSearchResponse.model_validate(payload)
    assert error.value.errors()[0]["loc"] == ("passages", 0, "citation")
