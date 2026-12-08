"""SubQ prepaid models through the Codex CLI's OpenAI-compatible transport (issue #4991).

SubQ is a prepaid, OpenAI-compatible endpoint. The endpoint and key are
operator-supplied (``SUBQ_BASE_URL`` / ``SUBQ_API_KEY``) so no endpoint is
hard-coded in the repository; the Codex CLI reaches it through ``OPENAI_BASE_URL``
and ``OPENAI_API_KEY``. Spend is gated by the prepaid allowlist
(:mod:`staff.prepaid_allowlist`), never by a subscription plan window.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Mapping

from staff.qwen_provider import _service_path_candidates

SUBQ_DEFAULT_MODEL = "subq-snap-1.3"


class SubQNotConfigured(ValueError):
    """Raised when SubQ's endpoint or key is missing from the environment."""


def _credentials(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    source = os.environ if env is None else env
    key = source.get("SUBQ_API_KEY", "").strip()
    base_url = source.get("SUBQ_BASE_URL", "").strip()
    if not key or not base_url:
        raise SubQNotConfigured("SubQ requires SUBQ_API_KEY and SUBQ_BASE_URL")
    return key, base_url


def subq_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build the child-process env that points Codex at SubQ's OpenAI-compatible API."""
    key, base_url = _credentials(env)
    source = os.environ if env is None else env
    model = source.get("SUBQ_MODEL", "").strip() or SUBQ_DEFAULT_MODEL
    return {
        "OPENAI_API_KEY": key,
        "OPENAI_BASE_URL": base_url,
        "OPENAI_MODEL": model,
    }


def subq_available() -> bool:
    """True only when SubQ is configured and the Codex CLI is installed."""
    try:
        _credentials()
    except SubQNotConfigured:
        return False
    return shutil.which("codex", path=_service_path_candidates()) is not None
