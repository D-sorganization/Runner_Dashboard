"""Issue #5097: help_chat must keep system static-before-volatile.

The volatile current_tab belongs after the question in the user message,
never inside the (cacheable) system prefix.
"""

from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

BACKEND_DIR = os.path.join(os.path.dirname(__file__), "..", "backend")
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, os.path.abspath(BACKEND_DIR))


class TestHelpChatCachePrefix(unittest.IsolatedAsyncioTestCase):
    async def test_system_static_and_current_tab_in_user_message(self) -> None:
        import server  # noqa: PLC0415
        from models.requests import HelpChatRequest  # noqa: PLC0415

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"content": [{"text": "Use Remediation."}]}
        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.post = AsyncMock(return_value=mock_resp)

        captured: dict = {}

        async def capture_post(*args, **kwargs):
            captured.update(kwargs.get("json", {}))
            return mock_resp

        mock_client.post = AsyncMock(side_effect=capture_post)
        # Avoid every DASHBOARD_FAQ key substring so the FAQ short-circuit is skipped.
        question = "How do I frobnicate a widget?"
        with (
            patch.dict(os.environ, {"ANTHROPIC_API_KEY": "test-key"}),  # pragma: allowlist secret
            patch("httpx.AsyncClient", return_value=mock_client),
        ):
            result = await server.help_chat(
                HelpChatRequest(question=question, current_tab="remediation"),
                MagicMock(),
                principal=MagicMock(),
            )
        self.assertEqual(result["answer"], "Use Remediation.")
        self.assertEqual(captured["cache_control"], {"type": "ephemeral"})
        self.assertIsInstance(captured["system"], list)
        self.assertNotIn("remediation", captured["system"][0]["text"])
        content = captured["messages"][0]["content"]
        self.assertTrue(content.startswith(question))
        self.assertIn("remediation", content[len(question) :])


if __name__ == "__main__":
    unittest.main()
