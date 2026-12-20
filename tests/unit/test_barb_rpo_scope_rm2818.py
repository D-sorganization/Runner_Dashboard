"""RM#2818 / #5171: barb status must state what RPO=0 does and does not cover."""

from __future__ import annotations

from pathlib import Path

import pytest

from staff import barb_runtime


def _assert_rpo_scope(scope: object) -> None:
    assert isinstance(scope, dict), "status must carry rpo_scope"
    assert scope["rpo_seconds"] == 0
    assert type(scope["rpo_seconds"]) is int  # not bool
    assert scope["covers"] == "authority_durable_commit"
    assert "authority_disk_loss" in scope["excludes"]
    assert scope["synchronous_standby"] is False
    assert scope["rto_target_minutes"] == 15
    assert scope["rto_measured_minutes"] is None


@pytest.mark.unit
def test_status_carries_rpo_scope_when_role_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("BARB_AUTHORITY_NODE", "BARB_AUTHORITY_URL", "BARB_AUTHORITY_EPOCH"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(barb_runtime, "local_node_name", lambda: "CT")
    barb_runtime.reset_authority_config()
    try:
        status = barb_runtime.barb_status()
        assert status["role"] == "unset"
        _assert_rpo_scope(status.get("rpo_scope"))
    finally:
        barb_runtime.reset_authority_config()


@pytest.mark.unit
def test_status_carries_rpo_scope_for_authority(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff.conversations import ConversationStore

    conv = ConversationStore(tmp_path / "ct.sqlite3")
    monkeypatch.setenv("BARB_AUTHORITY_NODE", "CT")
    monkeypatch.setenv("BARB_AUTHORITY_URL", "http://ct:8321")
    monkeypatch.setenv("BARB_AUTHORITY_EPOCH", "1")
    monkeypatch.setattr(barb_runtime, "local_node_name", lambda: "CT")
    monkeypatch.setattr(barb_runtime, "get_conversation_store", lambda: conv)
    barb_runtime.reset_authority_config()
    try:
        status = barb_runtime.barb_status()
        assert status["role"] == "authority"
        _assert_rpo_scope(status.get("rpo_scope"))
        # Each call returns a fresh scope; mutating one must not leak into the next.
        status["rpo_scope"]["excludes"].append("mutated")
        _assert_rpo_scope(barb_runtime.barb_status()["rpo_scope"])
    finally:
        barb_runtime.reset_authority_config()
        conv.close()
