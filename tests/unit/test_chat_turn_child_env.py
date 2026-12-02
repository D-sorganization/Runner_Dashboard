"""Invariant: a staff chat turn never leaks parent secrets into the provider CLI child.

Wave A Rank 9 (th_4d15783fb4dd): the non-DeepSeek branch of ``ChatTurnRunner``
copied the whole parent ``os.environ`` (minus ``DEEPSEEK_API_KEY``) into the CLI
child, so dashboard secrets such as ``GITHUB_TOKEN`` or ``SESSION_SECRET``
reached a model-driven process. Only intended variables may pass: the scrubbed
environment plus the explicit subscription-credential allowlist.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from staff.chat import ChatTurnRunner
from staff.conversations import ConversationStore, get_conversation_store, reset_conversation_store
from staff.thread_bus import reset_thread_bus

_PARENT_SECRETS = {
    "GITHUB_TOKEN": "ghs_parent_secret",
    "GH_TOKEN": "ghs_parent_secret_2",
    "DASHBOARD_API_KEY": "dash-secret",
    "SESSION_SECRET": "session-secret",
    "AWS_SECRET_ACCESS_KEY": "aws-secret",
    "MAXWELL_API_TOKEN": "maxwell-secret",
}


@pytest.fixture
def conv_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ConversationStore:
    monkeypatch.setattr("staff.chat_turn_runner.version_gate", lambda *_: None)
    reset_conversation_store()
    reset_thread_bus()
    return get_conversation_store(tmp_path / "child_env.sqlite3")


async def _captured_child_env(conv_store: ConversationStore, provider: str) -> dict[str, str]:
    thread = conv_store.create_thread(title="env", role="barb", created_by="alice")
    user_msg = conv_store.add_message(thread.id, author_kind="user", author="alice", body_md="hi")
    placeholder = conv_store.add_message(thread.id, author_kind="role", author="barb", delivery="pending")
    runner = ChatTurnRunner(conv_store=conv_store)
    captured: dict[str, str] = {}

    def fake_spawn(*_args: Any, **kwargs: Any) -> MagicMock:
        captured.update(kwargs["env"])
        proc = MagicMock()
        proc.returncode = 0
        proc.stdout = iter([json.dumps({"type": "content_block_delta", "delta": {"text": "ok"}})])
        proc.stderr = iter([])
        proc.poll.return_value = 0
        return proc

    with patch.object(runner, "_spawn_cli_process", side_effect=fake_spawn):
        await runner.execute_turn(
            thread_id=thread.id,
            user_message_id=user_msg.id,
            placeholder_id=placeholder.id,
            role_name="barb",
            provider=provider,
        )
    assert captured, "the provider CLI was never spawned"
    return captured


@pytest.mark.unit
@pytest.mark.parametrize("provider", ["claude", "codex"])
async def test_chat_child_env_drops_parent_secrets(
    conv_store: ConversationStore, monkeypatch: pytest.MonkeyPatch, provider: str
) -> None:
    for key, value in _PARENT_SECRETS.items():
        monkeypatch.setenv(key, value)

    env = await _captured_child_env(conv_store, provider)

    leaked = sorted(key for key in _PARENT_SECRETS if key in env)
    assert leaked == [], f"parent secrets leaked to {provider} chat child: {leaked}"


@pytest.mark.unit
async def test_chat_child_env_keeps_subscription_login_and_runtime_basics(
    conv_store: ConversationStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-subscription")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_parent_secret")

    env = await _captured_child_env(conv_store, "claude")

    assert env.get("CLAUDE_CODE_OAUTH_TOKEN") == "sk-ant-oat-subscription"
    assert "PATH" in env or "Path" in env
    assert "GITHUB_TOKEN" not in env
