"""Fail-closed privacy & taint fences for provider dispatch (WP3, issue #5038).

Three fences, all denying by default:

* **Visibility check** — a repository's GitHub visibility is parsed strictly
  (:func:`visibility_from_github_payload`); anything missing or malformed is
  :attr:`RepoVisibility.UNKNOWN`, which is treated as non-public, never as
  public.
* **Secret/PII scan** — :func:`scan_text` flags credential-shaped and PII
  shaped content. Findings carry kind/category/offsets only; the matched
  value is never echoed into decisions, errors, or logs.
* **Taint tracking** — :func:`effective_content_level` joins the caller's
  base classification (:class:`private_mode.Level`) with visibility and scan
  findings via ``max_join`` semantics: levels only ever rise. Secret findings
  taint content to ``SENSITIVE``; private/unknown visibility and PII taint
  to at least ``INTERNAL``.

A provider may receive ``INTERNAL``/``SENSITIVE`` content only when it
explicitly declares ``private_ok=True`` *and* neither logs nor trains on
prompts. Providers without those declarations — including registry entries
that predate the WP1 versioned schema — fail closed. Unknown providers are
denied even for public content.

Design by Contract: every public function validates its preconditions and
raises :class:`PrivacyFenceError` (with a stable ``reason_code``) instead of
guessing. Law of Demeter: the fence reads only flat scalar attributes of a
provider entry and a flat GitHub payload mapping.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
from typing import Any

from private_mode import ClassificationEnvelope, Level, max_join, propagate_envelope, validate_envelope

__all__ = [
    "PrivacyContext",
    "PrivacyDecision",
    "PrivacyFenceError",
    "RepoVisibility",
    "ScanFinding",
    "assert_provider_may_receive",
    "effective_content_level",
    "evaluate_provider_access",
    "findings_for_texts",
    "provider_is_private_recipient",
    "provider_logs_or_trains",
    "provider_private_ok",
    "scan_text",
    "taint_envelope_for_content",
    "visibility_from_github_payload",
]


class PrivacyFenceError(RuntimeError):
    """A privacy-fence contract violation or a refused provider delivery.

    Carries a stable ``reason_code``; the message names kinds and reasons
    only and never echoes scanned content.
    """

    def __init__(self, reason_code: str, message: str = "") -> None:
        self.reason_code = reason_code
        super().__init__(message or reason_code)


class RepoVisibility(Enum):
    """GitHub repository visibility; UNKNOWN fails closed as non-public."""

    PUBLIC = "public"
    PRIVATE = "private"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class ScanFinding:
    """One secret/PII hit: kind, category, and span — never the value."""

    kind: str
    category: str  # "secret" | "pii"
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class PrivacyContext:
    """Caller-supplied fence inputs: known visibility + base classification."""

    visibility: RepoVisibility
    base_level: Level = Level.PUBLIC


@dataclass(frozen=True, slots=True)
class PrivacyDecision:
    """Outcome of :func:`evaluate_provider_access` (deny by default)."""

    allowed: bool
    reason_code: str
    effective_level: Level
    visibility: RepoVisibility
    finding_kinds: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Visibility check
# ---------------------------------------------------------------------------


def visibility_from_github_payload(payload: object) -> RepoVisibility:
    """Parse repo visibility from a GitHub payload mapping, failing closed.

    Accepts the REST shape (``{"private": bool}``), the GraphQL shape
    (``{"isPrivate": bool}``), and ``gh repo view --json visibility``
    (``{"visibility": "PUBLIC"|"PRIVATE"}``). The first recognized key
    decides; a malformed value, a non-mapping payload, or no recognized key
    yields :attr:`RepoVisibility.UNKNOWN`.
    """
    if not isinstance(payload, Mapping):
        return RepoVisibility.UNKNOWN
    for key in ("private", "isPrivate"):
        if key in payload:
            value = payload[key]
            if isinstance(value, bool):
                return RepoVisibility.PRIVATE if value else RepoVisibility.PUBLIC
            return RepoVisibility.UNKNOWN
    if "visibility" in payload:
        value = payload["visibility"]
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized == "PRIVATE":
                return RepoVisibility.PRIVATE
            if normalized == "PUBLIC":
                return RepoVisibility.PUBLIC
        return RepoVisibility.UNKNOWN
    return RepoVisibility.UNKNOWN


# ---------------------------------------------------------------------------
# Secret / PII scan
# ---------------------------------------------------------------------------

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    (
        "credential_assignment",
        re.compile(
            r"\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd)\s*[:=]\s*[\"']?[^\s\"',;]{8,}",
            re.IGNORECASE,
        ),
    ),
)
_PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("email", re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")),
    ("us_ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
)
_CARD_PATTERN = re.compile(r"\b(?:\d{4}[ -]?){3}\d{4}\b")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for index, char in enumerate(reversed(digits)):
        digit = int(char)
        if index % 2 == 1:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


def scan_text(text: str) -> tuple[ScanFinding, ...]:
    """Scan *text* for secret- and PII-shaped content (fail closed on types).

    Findings are deduplicated and sorted by span. Credit-card candidates
    must pass the Luhn check so order numbers do not taint content.
    """
    if not isinstance(text, str):
        raise PrivacyFenceError("invalid_scan_input", "scan_text: text must be a str")
    findings: list[ScanFinding] = []
    for kind, pattern in _SECRET_PATTERNS:
        findings.extend(ScanFinding(kind, "secret", m.start(), m.end()) for m in pattern.finditer(text))
    for kind, pattern in _PII_PATTERNS:
        findings.extend(ScanFinding(kind, "pii", m.start(), m.end()) for m in pattern.finditer(text))
    for match in _CARD_PATTERN.finditer(text):
        digits = re.sub(r"\D", "", match.group(0))
        if len(digits) == 16 and _luhn_ok(digits):
            findings.append(ScanFinding("credit_card", "pii", match.start(), match.end()))
    unique = sorted({(f.kind, f.category, f.start, f.end) for f in findings}, key=lambda t: (t[2], t[3], t[0]))
    return tuple(ScanFinding(kind, category, start, end) for kind, category, start, end in unique)


def findings_for_texts(*texts: object) -> tuple[ScanFinding, ...]:
    """Scan several text fields and merge findings (spans are per-field)."""
    merged: list[ScanFinding] = []
    for text in texts:
        if text is None:
            continue
        merged.extend(scan_text(text if isinstance(text, str) else str(text)))
    return tuple(merged)


# ---------------------------------------------------------------------------
# Taint tracking
# ---------------------------------------------------------------------------


def _validated_inputs(
    visibility: RepoVisibility, base_level: Level, findings: tuple[ScanFinding, ...]
) -> tuple[ScanFinding, ...]:
    if not isinstance(visibility, RepoVisibility):
        raise PrivacyFenceError("invalid_visibility", "visibility must be a RepoVisibility")
    if not isinstance(base_level, Level):
        raise PrivacyFenceError("invalid_level", "base_level must be a private_mode.Level")
    if not isinstance(findings, tuple) or not all(isinstance(f, ScanFinding) for f in findings):
        raise PrivacyFenceError("invalid_findings", "findings must be a tuple of ScanFinding")
    return findings


def effective_content_level(
    *,
    visibility: RepoVisibility,
    base_level: Level = Level.PUBLIC,
    findings: tuple[ScanFinding, ...] = (),
) -> Level:
    """Join base level, visibility, and findings; the result never lowers.

    Private or unknown visibility taints to at least ``INTERNAL``; a secret
    finding taints to ``SENSITIVE``; a PII finding to at least ``INTERNAL``.
    """
    checked = _validated_inputs(visibility, base_level, findings)
    level = base_level
    if visibility is not RepoVisibility.PUBLIC:
        level = max_join(level, Level.INTERNAL)
    for finding in checked:
        level = max_join(level, Level.SENSITIVE if finding.category == "secret" else Level.INTERNAL)
    return level


def taint_envelope_for_content(
    envelope: ClassificationEnvelope | Mapping[str, Any],
    *,
    visibility: RepoVisibility,
    base_level: Level = Level.PUBLIC,
    findings: tuple[ScanFinding, ...] = (),
) -> ClassificationEnvelope:
    """Raise *envelope* to the content's effective level (epoch bumps on upgrade)."""
    validated = validate_envelope(envelope)
    effective = effective_content_level(visibility=visibility, base_level=base_level, findings=findings)
    if effective > validated.level:
        return propagate_envelope(validated, hop="privacy_fence_taint", requested_level=effective)
    return validated


# ---------------------------------------------------------------------------
# Provider access decision
# ---------------------------------------------------------------------------


def provider_private_ok(entry: object) -> bool:
    """True only when *entry* explicitly declares ``private_ok=True``."""
    return getattr(entry, "private_ok", False) is True


def provider_logs_or_trains(entry: object) -> bool:
    """True unless *entry* explicitly clears both logging and training.

    Undeclared values fail closed: a provider with no privacy declarations
    is assumed to log prompts.
    """
    logs = getattr(entry, "logs_prompts", True)
    trains = getattr(entry, "trains_on_prompts", True)
    return logs is not False or trains is not False


def provider_is_private_recipient(entry: object) -> bool:
    """True only for an explicit ``private_ok`` provider that does not log/train."""
    return provider_private_ok(entry) and not provider_logs_or_trains(entry)


def evaluate_provider_access(
    entry: object,
    *,
    visibility: RepoVisibility,
    base_level: Level = Level.PUBLIC,
    findings: tuple[ScanFinding, ...] = (),
) -> PrivacyDecision:
    """Decide whether *entry* may receive content of the given taint.

    Decision table (first match wins): unknown provider -> deny; PUBLIC
    effective level -> allow any known provider; otherwise the provider
    must be an explicit private recipient. A provider claiming
    ``private_ok`` while logging/training is denied as not private-ok.
    """
    effective = effective_content_level(visibility=visibility, base_level=base_level, findings=findings)
    kinds = tuple(sorted({f.kind for f in findings}))
    if entry is None:
        return PrivacyDecision(False, "unknown_provider", effective, visibility, kinds)
    if effective is Level.PUBLIC:
        return PrivacyDecision(True, "ok", effective, visibility, kinds)
    if provider_private_ok(entry) and provider_logs_or_trains(entry):
        return PrivacyDecision(False, "provider_not_private_ok", effective, visibility, kinds)
    if not provider_is_private_recipient(entry):
        if effective is Level.SENSITIVE:
            return PrivacyDecision(False, "sensitive_content_not_private_ok", effective, visibility, kinds)
        if visibility is not RepoVisibility.PUBLIC:
            return PrivacyDecision(False, "visibility_not_public", effective, visibility, kinds)
        return PrivacyDecision(False, "provider_not_private_ok", effective, visibility, kinds)
    return PrivacyDecision(True, "ok", effective, visibility, kinds)


def assert_provider_may_receive(
    entry: object,
    *,
    visibility: RepoVisibility,
    base_level: Level = Level.PUBLIC,
    findings: tuple[ScanFinding, ...] = (),
) -> PrivacyDecision:
    """Return the allowing decision or raise :class:`PrivacyFenceError`."""
    decision = evaluate_provider_access(entry, visibility=visibility, base_level=base_level, findings=findings)
    if not decision.allowed:
        raise PrivacyFenceError(
            decision.reason_code,
            f"privacy fence refused provider delivery: {decision.reason_code} "
            f"(effective_level={decision.effective_level.name}, "
            f"visibility={decision.visibility.name}, finding_kinds={','.join(decision.finding_kinds) or 'none'})",
        )
    return decision
