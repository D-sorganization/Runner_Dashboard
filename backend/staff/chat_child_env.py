"""Environment for a staff chat turn's provider CLI child (Wave A Rank 9, th_4d15783fb4dd).

A chat child is a model-driven process, so it must never inherit dashboard
secrets (``GITHUB_TOKEN``, ``SESSION_SECRET``, cloud keys, ...). Every provider
starts from :func:`security.safe_subprocess_env` -- the shared, rot-proof secret
scrub -- and only the explicit subscription-login allowlist below is passed
back through. Adapter credentials (DeepSeek, Qwen Token Plan, Ollama) are
injected afterwards by ``adapter.runtime_env()`` and are unaffected.
"""

from __future__ import annotations

import os

from security import safe_subprocess_env

# Subscription logins a CLI reads from its environment. Each matches the secret
# scrub's ``*_TOKEN``-style suffix rule, so it must be re-admitted explicitly.
# Pay-per-use API keys are never listed here (fleet subscription-only policy).
SUBSCRIPTION_LOGIN_ENV_ALLOWLIST: frozenset[str] = frozenset({"CLAUDE_CODE_OAUTH_TOKEN"})

_DEEPSEEK_PROVIDER = "deepseek-api"


def chat_child_env(provider_id: str, scratch_dir: str) -> dict[str, str]:
    """Return the scrubbed base environment for a chat turn's CLI child.

    Pre: ``provider_id`` and ``scratch_dir`` are non-empty.
    Post: no key the shared scrub treats as secret is present, except an
    allowlisted subscription login for a non-DeepSeek provider. The DeepSeek
    route additionally drops ``ANTHROPIC_CUSTOM_HEADERS`` and uses an isolated
    Claude config dir under ``scratch_dir`` so it can never reuse a
    subscription profile.
    """
    if not provider_id or not scratch_dir:
        raise ValueError("chat_child_env requires a provider id and a scratch dir")
    env = safe_subprocess_env()
    if provider_id == _DEEPSEEK_PROVIDER:
        env.pop("ANTHROPIC_CUSTOM_HEADERS", None)
        env["CLAUDE_CONFIG_DIR"] = os.path.join(scratch_dir, "deepseek-claude-config")
        return env
    env.update({key: os.environ[key] for key in SUBSCRIPTION_LOGIN_ENV_ALLOWLIST if os.environ.get(key)})
    return env
