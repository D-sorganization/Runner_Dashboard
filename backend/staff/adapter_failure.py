"""Per-adapter capacity / quota / rate-limit classification from CLI output (#2047)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_RATE_LIMIT_SIGNAL_RE = re.compile(
    r"(?:rate\s+limit|too many requests|http\s+429|error\s+code:\s*429|\b429\b(?!\d))",
    re.IGNORECASE,
)


def _rate_limit_signal(text: str) -> bool:
    return bool(_RATE_LIMIT_SIGNAL_RE.search(text or ""))


_UNKNOWN_MODEL_PATTERNS = (
    "unknown model",
    "model not found",
    "invalid model",
    "unsupported model",
    "no such model",
)

# `Error: model "gemini-helium" not found` — a quoted/bare name intervenes
# between "model" and "not found", so the plain substring misses it.
_UNKNOWN_MODEL_RE = re.compile(
    r"\bmodel\s+(?:\"[^\"]+\"|'[^']+'|[^\s\"':]+)\s+not\s+found\b",
    re.IGNORECASE,
)


def contains_unknown_model(text: str) -> bool:
    """True when text names an unknown/unavailable model (agy exit shape)."""
    lower = (text or "").lower()
    return any(pat in lower for pat in _UNKNOWN_MODEL_PATTERNS) or bool(_UNKNOWN_MODEL_RE.search(text or ""))


@dataclass(frozen=True)
class AdapterFailureHint:
    failure_class: str
    detail: str = ""


def _generic_quota_hint(lower: str) -> AdapterFailureHint | None:
    quota_patterns = (
        "exceeded your current quota",
        "quota exhausted",
        "out of quota",
        "usage limit",
        "plan limit",
        "billing hard limit",
    )
    if "disk quota" in lower:
        return None
    if any(pat in lower for pat in quota_patterns):
        return AdapterFailureHint("quota_exhausted", "quota exhausted")
    return None


def adapter_failure_classification(provider: str, combined: str) -> tuple[str, bool, str, str] | None:
    """Return (failure_class, retryable, remediation, error) when adapter rules match."""
    lower = (combined or "").lower()
    hint = classify_adapter_output(provider, combined) or _generic_quota_hint(lower)
    if hint is None:
        return None
    if hint.failure_class == "rate_limited":
        return (
            "rate_limited",
            True,
            f"Provider {provider} rate limit reached; back off before retry.",
            hint.detail or f"Rate limit exceeded on {provider}",
        )
    return (
        hint.failure_class,
        True,
        (
            f"Provider {provider} reported {hint.failure_class}; "
            "the fleet failover chain will try the next allowed provider."
        ),
        hint.detail or hint.failure_class,
    )


def classify_adapter_output(provider: str, text: str) -> AdapterFailureHint | None:
    """Return a provider-specific failure class hint, or None to use generic rules."""
    pid = provider.lower().strip()
    lower = (text or "").lower()
    if not lower.strip():
        return None
    if pid == "codex":
        return _classify_codex(lower, text)
    if pid == "claude":
        return _classify_claude(lower, text)
    if pid in ("antigravity", "gemini"):
        return _classify_antigravity(lower, text)
    if pid == "cursor-agent":
        return _classify_cursor_agent(lower, text)
    if pid in ("grok", "grok_cli", "grok-cli"):
        return _classify_grok(lower, text)
    return None


def _classify_codex(lower: str, text: str) -> AdapterFailureHint | None:
    if "selected model is at capacity" in lower or "model is at capacity" in lower:
        return AdapterFailureHint("provider_capacity", text.strip()[:300])
    if "usage limit" in lower or "plan limit" in lower or "billing hard limit" in lower:
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if _rate_limit_signal(lower):
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    return None


def _classify_claude(lower: str, text: str) -> AdapterFailureHint | None:
    if "usage limit" in lower or "exceeded your maximum usage" in lower:
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if "529" in lower or "overloaded" in lower:
        return AdapterFailureHint("provider_capacity", text.strip()[:300])
    if _rate_limit_signal(lower):
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    return None


def _classify_antigravity(lower: str, text: str) -> AdapterFailureHint | None:
    # Quota/capacity signals outrank an incidental unknown-model phrase
    # (e.g. a stray "invalid model cache" line next to RESOURCE_EXHAUSTED).
    if "resource_exhausted" in lower and "quota" in lower:
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if "resource_exhausted" in lower:
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    if "quota exceeded" in lower or "out of quota" in lower:
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if "at capacity" in lower:
        return AdapterFailureHint("provider_capacity", text.strip()[:300])
    if _rate_limit_signal(lower):
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    if contains_unknown_model(text):
        # agy exits within ~1s on a model it does not offer (e.g. after a
        # model rename the node has not picked up). Fail over to the next
        # chain provider instead of dying as an unclassified failure.
        return AdapterFailureHint("upstream_unavailable", text.strip()[:300])
    return None


def _classify_cursor_agent(lower: str, text: str) -> AdapterFailureHint | None:
    if "usage limit" in lower or "usage-limit" in lower or "quota" in lower:
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if _rate_limit_signal(lower):
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    return None


def _classify_grok(lower: str, text: str) -> AdapterFailureHint | None:
    """Failure classification for standalone Grok CLI (#4131, #4133)."""
    if "at capacity" in lower or "overloaded" in lower or "server busy" in lower:
        return AdapterFailureHint("provider_capacity", text.strip()[:300])
    if (
        "usage limit" in lower
        or "usage-limit" in lower
        or "quota" in lower
        or "credits" in lower
        or "credit limit" in lower
        or "plan limit" in lower
        or "billing hard limit" in lower
    ):
        return AdapterFailureHint("quota_exhausted", text.strip()[:300])
    if _rate_limit_signal(lower):
        return AdapterFailureHint("rate_limited", text.strip()[:300])
    return None


def parse_chain_summary(attempts: list[dict[str, str]]) -> str:
    """Human brief: 'Codex was out, ran on Claude'."""
    if not attempts:
        return ""
    failed = [a for a in attempts if a.get("outcome") != "succeeded"]
    if not failed:
        return ""
    last_fail = failed[-1]
    success = next((a for a in reversed(attempts) if a.get("outcome") == "succeeded"), None)
    prov = last_fail.get("provider", "?")
    if success and success.get("provider") != prov:
        return f"{prov} was unavailable ({last_fail.get('outcome', 'failed')}); ran on {success.get('provider')}"
    return f"{prov} unavailable ({last_fail.get('outcome', 'failed')})"
