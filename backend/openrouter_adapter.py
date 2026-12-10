"""Narrow, fail-closed OpenRouter CLI adapter (issue #5083).

Scope is deliberately small: this module only *builds* the argv for the
local ``openrouter`` CLI binary. It executes nothing, reads no credentials,
and holds no dispatch state. The caller owns execution and any fleet
identity preflight on its lane.

Fail-closed contract (Design by Contract): :func:`build_openrouter_argv`
refuses with :class:`OpenRouterRefusal` unless every precondition holds —
the provider is explicitly enabled, an API key is present, and the binary
resolved. The registry entry ships ``enabled=False`` (issue #5083), so the
default state of the fleet is refusal, not dispatch.
"""

from __future__ import annotations

import re

#: Model ids are ``vendor/model`` slugs; anything outside this alphabet
#: (whitespace, shell metacharacters, leading dashes) is refused rather
#: than sanitised.
_MODEL_RE = re.compile(r"^[a-z0-9][a-z0-9._/-]*$")

#: Hard cap on prompt size accepted into an argv. Review prompts are small;
#: an oversized prompt is a caller bug, refused instead of truncated.
MAX_PROMPT_CHARS = 200_000


class OpenRouterRefusal(ValueError):
    """Raised when the adapter refuses to build an invocation (fail-closed)."""


def build_openrouter_argv(
    prompt: str,
    *,
    model: str | None = None,
    enabled: bool,
    api_key_present: bool,
    binary_path: str | None,
) -> list[str]:
    """Build the ``openrouter run`` argv, or refuse.

    Preconditions (all required; any failure raises
    :class:`OpenRouterRefusal` and nothing is executed by this module):

    - ``enabled`` is ``True`` — the operator has opted this provider in.
    - ``api_key_present`` is ``True`` — a key exists in the environment.
    - ``binary_path`` is a non-blank resolved CLI path.
    - ``prompt`` is non-blank and at most ``MAX_PROMPT_CHARS`` characters.
    - ``model``, when given, matches the slug alphabet in ``_MODEL_RE``.
    """
    if not enabled:
        raise OpenRouterRefusal("openrouter provider is not enabled")
    if not api_key_present:
        raise OpenRouterRefusal("OPENROUTER_API_KEY is not set")
    if binary_path is None or not binary_path.strip():
        raise OpenRouterRefusal("openrouter CLI binary not found on PATH")
    if not prompt or not prompt.strip():
        raise OpenRouterRefusal("prompt must be non-empty")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise OpenRouterRefusal(f"prompt exceeds {MAX_PROMPT_CHARS} characters")
    argv = [binary_path, "run"]
    if model is not None:
        if not _MODEL_RE.match(model):
            raise OpenRouterRefusal(f"invalid model id: {model!r}")
        argv += ["--model", model]
    argv.append(prompt)
    return argv
