"""
Tests for assistant_tools.py — Issue #89 tool-use layer.

Covers:
- Tool allowlist contents and Anthropic tool-definition shape
- Audit log record / history
- call_anthropic_with_tools (mocked httpx)
- execute_tool allowlist enforcement, confirmation contract, routing
"""

from __future__ import annotations  # noqa: E402

import os  # noqa: E402
import sys  # noqa: E402
import unittest  # noqa: E402
from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

import httpx  # noqa: F401  # imported so we can patch httpx.AsyncClient  # noqa: E402

# Ensure the backend directory is on sys.path when running from repo root
BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(BACKEND_DIR))

import assistant_tools  # noqa: E402  # noqa: E402
from assistant_tools import (  # noqa: E402  # noqa: E402
    _TOOL_AUDIT_LOG,
    TOOL_ALLOWLIST,
    _record_audit,
    get_audit_history,
    get_tool_definitions,
)


class TestToolAllowlist(unittest.TestCase):
    """TOOL_ALLOWLIST shape and Anthropic-compatibility."""

    def test_expected_tools_present(self) -> None:
        expected = {
            "list_open_prs",
            "list_open_issues",
            "get_failed_runs",
            "get_repos",
            "refresh_dashboard_data",
            "dispatch_agent_to_pr",
            "dispatch_agent_to_issue",
            "dispatch_remediation",
        }
        self.assertTrue(expected.issubset(set(TOOL_ALLOWLIST.keys())))

    def test_read_only_tools_do_not_require_confirmation(self) -> None:
        read_only = {
            "list_open_prs",
            "list_open_issues",
            "get_failed_runs",
            "get_repos",
            "refresh_dashboard_data",
        }
        for name in read_only:
            self.assertFalse(
                TOOL_ALLOWLIST[name]["requires_confirmation"],
                f"{name} should NOT require confirmation",
            )

    def test_state_changing_tools_require_confirmation(self) -> None:
        state_changing = {
            "dispatch_agent_to_pr",
            "dispatch_agent_to_issue",
            "dispatch_remediation",
        }
        for name in state_changing:
            self.assertTrue(
                TOOL_ALLOWLIST[name]["requires_confirmation"],
                f"{name} MUST require confirmation",
            )

    def test_tool_definitions_schema(self) -> None:
        defs = get_tool_definitions()
        self.assertEqual(len(defs), len(TOOL_ALLOWLIST))
        for defn in defs:
            self.assertIn("name", defn)
            self.assertIn("description", defn)
            self.assertIn("input_schema", defn)
            self.assertIsInstance(defn["input_schema"], dict)

    def test_all_tools_have_backend_endpoint(self) -> None:
        for name, spec in TOOL_ALLOWLIST.items():
            self.assertIn("backend_endpoint", spec, f"{name} missing backend_endpoint")


class TestAuditLog(unittest.TestCase):
    """_record_audit and get_audit_history."""

    def setUp(self) -> None:
        _TOOL_AUDIT_LOG.clear()

    def test_record_audit_appends_entry(self) -> None:
        entry = _record_audit(
            tool_name="list_open_prs",
            tool_call_id="call_001",
            inputs={},
            outcome="ok",
            success=True,
            approved_by="n/a",
            note="",
        )
        self.assertEqual(entry["tool_name"], "list_open_prs")
        self.assertTrue(entry["assistant"])
        self.assertIn("timestamp", entry)
        self.assertEqual(len(_TOOL_AUDIT_LOG), 1)

    def test_get_audit_history_newest_first(self) -> None:
        for i in range(5):
            _record_audit(
                tool_name=f"tool_{i}",
                tool_call_id=f"call_{i}",
                inputs={},
                outcome="ok",
                success=True,
                approved_by="n/a",
                note="",
            )
        history = get_audit_history(limit=5)
        # newest first → last appended should be first
        self.assertEqual(history[0]["tool_name"], "tool_4")

    def test_get_audit_history_limit_respected(self) -> None:
        for i in range(10):
            _record_audit(
                tool_name="list_open_prs",
                tool_call_id=f"c{i}",
                inputs={},
                outcome="ok",
                success=True,
                approved_by="n/a",
                note="",
            )
        self.assertEqual(len(get_audit_history(limit=3)), 3)

    def test_audit_entry_has_required_fields(self) -> None:
        entry = _record_audit(
            tool_name="dispatch_agent_to_pr",
            tool_call_id="call_xyz",
            inputs={"repository": "foo/bar", "number": 42},
            outcome="ok",
            success=True,
            approved_by="dieter",
            note="Approved via UI",
        )
        for field in (
            "timestamp",
            "tool_name",
            "tool_call_id",
            "inputs",
            "outcome",
            "success",
            "assistant",
            "approved_by",
            "note",
        ):
            self.assertIn(field, entry, f"Missing field: {field}")


class TestCallAnthropicWithTools(unittest.IsolatedAsyncioTestCase):
    """call_anthropic_with_tools — mocked httpx."""

    async def test_end_turn_response(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "Here is your answer."}],
        }

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await assistant_tools.call_anthropic_with_tools(
                api_key="test-key",
                prompt="What is the state of the fleet?",
                context={"current_tab": "overview"},
            )

        self.assertEqual(result["stop_reason"], "end_turn")
        self.assertIn("Here is your answer", result["message"]["content"])
        self.assertEqual(result["tool_calls"], [])

    async def test_tool_use_response(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "tool_use",
            "content": [
                {"type": "text", "text": "I will fetch open PRs."},
                {
                    "type": "tool_use",
                    "id": "call_abc",
                    "name": "list_open_prs",
                    "input": {"limit": 10},
                },
            ],
        }

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await assistant_tools.call_anthropic_with_tools(
                api_key="test-key",
                prompt="Show me open PRs",
                context={"current_tab": "prs"},
            )

        self.assertEqual(result["stop_reason"], "tool_use")
        self.assertEqual(len(result["tool_calls"]), 1)
        tc = result["tool_calls"][0]
        self.assertEqual(tc["name"], "list_open_prs")
        self.assertEqual(tc["id"], "call_abc")
        self.assertFalse(tc["requires_confirmation"])

    async def test_state_changing_tool_marked_requires_confirmation(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "tool_use",
            "content": [
                {
                    "type": "tool_use",
                    "id": "call_dispatch",
                    "name": "dispatch_agent_to_pr",
                    "input": {
                        "repository": "D-sorganization/foo",
                        "number": 5,
                        "provider": "claude_code_cli",
                        "prompt": "Fix it",
                    },
                }
            ],
        }

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)

        with patch("httpx.AsyncClient", return_value=mock_client):
            result = await assistant_tools.call_anthropic_with_tools(
                api_key="test-key",
                prompt="Fix PR 5 in D-sorganization/foo",
                context={"current_tab": "prs"},
            )

        tc = result["tool_calls"][0]
        self.assertTrue(tc["requires_confirmation"])

    async def test_raises_on_api_error(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 401
        mock_resp.text = "Unauthorized"

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)

        with patch("httpx.AsyncClient", return_value=mock_client):
            with self.assertRaises(RuntimeError) as ctx:
                await assistant_tools.call_anthropic_with_tools(
                    api_key="bad-key",
                    prompt="anything",
                    context={"current_tab": "overview"},
                )
        self.assertIn("401", str(ctx.exception))


class TestCacheControlPayload(unittest.TestCase):
    """Issue #5097: Anthropic prompt-caching payload shape."""

    def test_top_level_and_static_block_cache_control(self) -> None:
        payload = assistant_tools.build_anthropic_payload(
            model="claude-test",
            system_prompt=assistant_tools.ASSISTANT_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": "Current tab: prs\n\nShow PRs"}],
            tools_enabled=True,
        )
        self.assertEqual(payload["cache_control"], {"type": "ephemeral"})
        self.assertIsInstance(payload["system"], list)
        self.assertEqual(len(payload["system"]), 1)
        self.assertEqual(payload["system"][0]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        # Volatile current_tab lives in messages, never in the static system prefix.
        self.assertNotIn("prs", payload["system"][0]["text"])

    def test_last_tool_carries_1h_cache_control_without_mutating_defs(self) -> None:
        before = get_tool_definitions()
        payload = assistant_tools.build_anthropic_payload(
            model="claude-test",
            system_prompt="static",
            messages=[{"role": "user", "content": "hi"}],
            tools_enabled=True,
        )
        self.assertEqual(payload["tools"][-1]["cache_control"], {"type": "ephemeral", "ttl": "1h"})
        self.assertNotIn("cache_control", get_tool_definitions()[-1])
        self.assertEqual(before, get_tool_definitions())

    def test_tools_disabled_omits_tools_but_keeps_caching(self) -> None:
        payload = assistant_tools.build_anthropic_payload(
            model="claude-test",
            system_prompt="static",
            messages=[{"role": "user", "content": "hi"}],
            tools_enabled=False,
        )
        self.assertNotIn("tools", payload)
        self.assertEqual(payload["cache_control"], {"type": "ephemeral"})

    def test_help_chat_payload_static_before_volatile(self) -> None:
        a = assistant_tools.build_help_chat_payload(question="How do I dispatch?", current_tab="remediation", model="m")
        b = assistant_tools.build_help_chat_payload(question="How do I dispatch?", current_tab="machines", model="m")
        self.assertEqual(a["system"], b["system"])
        self.assertEqual(a["cache_control"], {"type": "ephemeral"})
        self.assertEqual(a["system"][0]["cache_control"]["ttl"], "1h")
        self.assertNotIn("remediation", a["system"][0]["text"])
        content = a["messages"][0]["content"]
        self.assertTrue(content.startswith("How do I dispatch?"))
        self.assertIn("remediation", content[len("How do I dispatch?") :])


class TestCallAnthropicSendsCacheControl(unittest.IsolatedAsyncioTestCase):
    async def test_sent_payload_has_top_level_cache_control(self) -> None:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "ok"}],
        }
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)
        with patch("httpx.AsyncClient", return_value=mock_client):
            await assistant_tools.call_anthropic_with_tools(api_key="k", prompt="hi", context={"current_tab": "prs"})
        sent = mock_client.post.call_args.kwargs["json"]
        self.assertEqual(sent["cache_control"], {"type": "ephemeral"})
        self.assertEqual(sent["system"][0]["cache_control"]["ttl"], "1h")
        self.assertEqual(sent["tools"][-1]["cache_control"]["ttl"], "1h")


class TestExecuteTool(unittest.IsolatedAsyncioTestCase):
    """execute_tool routing and confirmation enforcement."""

    def setUp(self) -> None:
        _TOOL_AUDIT_LOG.clear()

    async def test_unknown_tool_raises_key_error(self) -> None:
        with self.assertRaises(KeyError):
            await assistant_tools.execute_tool(
                tool_name="rm_rf_everything",
                tool_call_id="c1",
                inputs={},
                confirmation=None,
                gh_api_fn=AsyncMock(),
                run_cmd_fn=AsyncMock(),
                normalize_repository_fn=lambda x: x,
                principal="test_principal",
                on_behalf_of="",
                correlation_id="",
                org="D-sorganization",
                repo_root=".",
            )

    async def test_state_changing_without_confirmation_raises(self) -> None:
        with self.assertRaises(PermissionError):
            await assistant_tools.execute_tool(
                tool_name="dispatch_agent_to_pr",
                tool_call_id="c2",
                inputs={
                    "repository": "foo/bar",
                    "number": 1,
                    "provider": "p",
                    "prompt": "x",
                },
                confirmation=None,
                gh_api_fn=AsyncMock(),
                run_cmd_fn=AsyncMock(),
                normalize_repository_fn=lambda x: x,
                principal="test_principal",
                on_behalf_of="",
                correlation_id="",
                org="D-sorganization",
                repo_root=".",
            )

    async def test_readonly_tool_auto_executes(self) -> None:
        gh_api_fn = AsyncMock(return_value={"prs": []})

        result = await assistant_tools.execute_tool(
            tool_name="list_open_prs",
            tool_call_id="c3",
            inputs={},
            confirmation=None,
            gh_api_fn=gh_api_fn,
            run_cmd_fn=AsyncMock(),
            normalize_repository_fn=lambda x: x,
            principal="test_principal",
            on_behalf_of="",
            correlation_id="",
            org="D-sorganization",
            repo_root=".",
        )

        self.assertTrue(result["result"] is not None)
        self.assertEqual(len(_TOOL_AUDIT_LOG), 1)
        entry = _TOOL_AUDIT_LOG[0]
        self.assertTrue(entry["success"])
        self.assertEqual(entry["approved_by"], "n/a")

    async def test_state_changing_with_confirmation_succeeds(self) -> None:
        dispatch_fn = AsyncMock(return_value={"status": "dispatched"})

        result = await assistant_tools.execute_tool(
            tool_name="dispatch_agent_to_pr",
            tool_call_id="c4",
            inputs={
                "repository": "foo/bar",
                "number": 3,
                "provider": "p",
                "prompt": "x",
            },
            confirmation={"approved_by": "dieter", "note": "confirmed in UI"},
            gh_api_fn=AsyncMock(),
            run_cmd_fn=dispatch_fn,
            normalize_repository_fn=lambda x: x,
            principal="test_principal",
            on_behalf_of="",
            correlation_id="",
            org="D-sorganization",
            repo_root=".",
        )

        self.assertTrue(result["result"] is not None)
        self.assertEqual(len(_TOOL_AUDIT_LOG), 1)
        entry = _TOOL_AUDIT_LOG[0]
        self.assertEqual(entry["approved_by"], "dieter")

    async def test_failed_tool_still_recorded_in_audit(self) -> None:
        gh_api_fn = AsyncMock(side_effect=RuntimeError("network error"))

        await assistant_tools.execute_tool(
            tool_name="list_open_prs",
            tool_call_id="c5",
            inputs={},
            confirmation=None,
            gh_api_fn=gh_api_fn,
            run_cmd_fn=AsyncMock(),
            normalize_repository_fn=lambda x: x,
            principal="test_principal",
            on_behalf_of="",
            correlation_id="",
            org="D-sorganization",
            repo_root=".",
        )

        self.assertEqual(len(_TOOL_AUDIT_LOG), 1)
        entry = _TOOL_AUDIT_LOG[0]
        self.assertFalse(entry["success"])
        self.assertIn("network error", entry["outcome"])


class TestAnthropicAdvisorToolBeta(unittest.IsolatedAsyncioTestCase):
    """Advisor Tool beta (#5099): opt-in via RD_ANTHROPIC_ADVISOR_ENABLED."""

    def _mock_client(self, content=None):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "stop_reason": "end_turn",
            "content": content or [{"type": "text", "text": "ok"}],
        }
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)
        return mock_client

    async def _call(self, mock_client, **kwargs):
        kwargs.setdefault("api_key", "test-key")
        kwargs.setdefault("prompt", "hi")
        kwargs.setdefault("context", {"current_tab": "overview"})
        with patch("httpx.AsyncClient", return_value=mock_client):
            return await assistant_tools.call_anthropic_with_tools(**kwargs)

    def test_advisor_disabled_by_default(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(assistant_tools.advisor_enabled())

    def test_advisor_env_parsing(self) -> None:
        for value in ("true", "1", "yes", "on", " TRUE "):
            with patch.dict(os.environ, {"RD_ANTHROPIC_ADVISOR_ENABLED": value}):
                self.assertTrue(assistant_tools.advisor_enabled(), value)
        for value in ("false", "0", "no", "off", "", "banana"):
            with patch.dict(os.environ, {"RD_ANTHROPIC_ADVISOR_ENABLED": value}):
                self.assertFalse(assistant_tools.advisor_enabled(), value)

    def test_advisor_tool_definition_shape_and_validation(self) -> None:
        tool = assistant_tools.get_advisor_tool_definition("claude-fable-5-2")
        self.assertEqual(tool["type"], "advisor_20260301")
        self.assertEqual(tool["name"], "advisor")
        self.assertEqual(tool["model"], "claude-fable-5-2")
        with self.assertRaises(ValueError):
            assistant_tools.get_advisor_tool_definition("claude-haiku-5-5")
        with self.assertRaises(ValueError):
            assistant_tools.get_advisor_tool_definition("")

    async def test_disabled_sends_no_beta_header_or_advisor_tool(self) -> None:
        mock_client = self._mock_client()
        await self._call(
            mock_client,
            advisor_enabled=False,
        )
        _, kwargs = mock_client.post.call_args
        self.assertNotIn("anthropic-beta", kwargs["headers"])
        tools = kwargs["json"]["tools"]
        self.assertTrue(all(t.get("type") != "advisor_20260301" for t in tools))

    async def test_enabled_via_env_sends_beta_header_and_advisor_tool(self) -> None:
        mock_client = self._mock_client()
        with patch.dict(os.environ, {"RD_ANTHROPIC_ADVISOR_ENABLED": "true"}):
            await self._call(mock_client, model="claude-sonnet-5-5")
        _, kwargs = mock_client.post.call_args
        self.assertEqual(kwargs["headers"]["anthropic-beta"], "advisor-tool-2026-03-01")
        payload = kwargs["json"]
        self.assertEqual(payload["model"], "claude-sonnet-5-5")
        advisor = [t for t in payload["tools"] if t.get("type") == "advisor_20260301"]
        self.assertEqual(len(advisor), 1)
        self.assertEqual(advisor[0]["name"], "advisor")
        self.assertEqual(advisor[0]["model"], "claude-opus-5-5")

    async def test_enabled_via_param_with_advisor_model_override(self) -> None:
        mock_client = self._mock_client()
        await self._call(
            mock_client,
            model="claude-haiku-5-5",
            advisor_enabled=True,
            advisor_model="claude-fable-5-2",
        )
        _, kwargs = mock_client.post.call_args
        self.assertEqual(kwargs["headers"]["anthropic-beta"], "advisor-tool-2026-03-01")
        advisor = kwargs["json"]["tools"][-1]
        self.assertEqual(advisor["model"], "claude-fable-5-2")

    async def test_explicit_false_overrides_enabled_env(self) -> None:
        mock_client = self._mock_client()
        with patch.dict(os.environ, {"RD_ANTHROPIC_ADVISOR_ENABLED": "true"}):
            await self._call(mock_client, model="claude-sonnet-5-5", advisor_enabled=False)
        _, kwargs = mock_client.post.call_args
        self.assertNotIn("anthropic-beta", kwargs["headers"])

    async def test_enabled_rejects_non_executor_model_before_http(self) -> None:
        mock_client = self._mock_client()
        with self.assertRaises(ValueError):
            await self._call(
                mock_client,
                model="claude-haiku-4-5-20251001",
                advisor_enabled=True,
            )
        mock_client.post.assert_not_called()

    async def test_enabled_rejects_unknown_advisor_model_before_http(self) -> None:
        mock_client = self._mock_client()
        with self.assertRaises(ValueError):
            await self._call(
                mock_client,
                model="claude-sonnet-5-5",
                advisor_enabled=True,
                advisor_model="claude-sonnet-5-5",
            )
        mock_client.post.assert_not_called()

    async def test_enabled_requires_tools_enabled(self) -> None:
        mock_client = self._mock_client()
        with self.assertRaises(ValueError):
            await self._call(
                mock_client,
                model="claude-sonnet-5-5",
                advisor_enabled=True,
                tools_enabled=False,
            )
        mock_client.post.assert_not_called()

    async def test_advisor_result_block_is_ignored_not_a_tool_call(self) -> None:
        mock_client = self._mock_client(
            content=[
                {"type": "advisor_tool_result", "content": [{"type": "text", "text": "advice"}]},
                {"type": "text", "text": "final answer"},
            ]
        )
        result = await self._call(mock_client, model="claude-haiku-5-5", advisor_enabled=True)
        self.assertEqual(result["message"]["content"], "final answer")
        self.assertEqual(result["tool_calls"], [])


if __name__ == "__main__":
    unittest.main()
