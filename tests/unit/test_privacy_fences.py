"""Fail-closed privacy & taint fences (WP3, issue #5038).

Covers the three fences named in the issue title: repo *visibility* checks
(unknown visibility is never assumed public), *taint* tracking (content level
only ever rises — private/unknown repos and secret/PII findings taint up),
and *secret/PII scanning* of content before it reaches a provider. A provider
may receive INTERNAL/SENSITIVE content only when it explicitly declares
``private_ok=True`` and does not log or train on prompts; providers without
those declarations (including registry entries predating the WP1 schema)
fail closed.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import privacy_fences as pf  # noqa: E402
from private_mode import Level  # noqa: E402


@dataclass(frozen=True)
class _FakeEntry:
    dashboard_id: str
    private_ok: bool = False
    logs_prompts: bool = True
    trains_on_prompts: bool = False


_PRIVATE_OK = _FakeEntry("local", private_ok=True, logs_prompts=False)
_LOGGING = _FakeEntry("logger")  # logs_prompts=True, private_ok=False
_CLAIMS_PRIVATE_BUT_LOGS = _FakeEntry("liar", private_ok=True, logs_prompts=True)


# --- visibility check -------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"private": True}, pf.RepoVisibility.PRIVATE),
        ({"private": False}, pf.RepoVisibility.PUBLIC),
        ({"visibility": "PRIVATE"}, pf.RepoVisibility.PRIVATE),
        ({"visibility": "public"}, pf.RepoVisibility.PUBLIC),
        ({"isPrivate": True}, pf.RepoVisibility.PRIVATE),
        ({"isPrivate": False}, pf.RepoVisibility.PUBLIC),
    ],
)
def test_visibility_parsed_from_github_payloads(payload, expected) -> None:
    assert pf.visibility_from_github_payload(payload) is expected


@pytest.mark.parametrize(
    "payload",
    [None, {}, {"private": "yes"}, {"private": 1}, {"visibility": "internal"}, {"name": "x/y"}, "PRIVATE", 42],
)
def test_visibility_unknown_fails_closed(payload) -> None:
    """Missing/malformed visibility is UNKNOWN — never assumed public."""
    assert pf.visibility_from_github_payload(payload) is pf.RepoVisibility.UNKNOWN


# --- secret / PII scan ------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("key AKIAIOSFODNN7EXAMPLE in log", "aws_access_key"),  # pragma: allowlist secret
        ("ghp_" + "a" * 36, "github_token"),
        ("github_pat_11ABCDEFG0aBcDeFgHiJkL", "github_token"),
        ("sk-" + "b" * 32, "api_key"),
        ("-----BEGIN RSA PRIVATE KEY-----\nabc", "private_key"),  # pragma: allowlist secret
        ('api_key = "supersecretvalue"', "credential_assignment"),  # pragma: allowlist secret
        ("contact jane.doe@example.com now", "email"),
        ("ssn 078-05-1120 on file", "us_ssn"),
        ("card 4111 1111 1111 1111 charged", "credit_card"),
    ],
)
def test_scan_detects_secrets_and_pii(text, kind) -> None:
    findings = pf.scan_text(text)
    assert kind in {f.kind for f in findings}
    for f in findings:  # findings never echo the matched secret/PII value
        assert text[f.start : f.end] not in (f.kind, f.category)
        assert f.end - f.start > 0


def test_scan_finding_does_not_echo_secret_value() -> None:
    secret = "AKIAIOSFODNN7EXAMPLE"  # pragma: allowlist secret
    findings = pf.scan_text(f"leaked {secret} here")
    assert findings
    assert secret not in repr(findings)
    assert secret not in str(findings[0].kind)


def test_scan_clean_text_has_no_findings() -> None:
    assert pf.scan_text("ruff check failed on backend/server.py line 42") == ()
    assert pf.scan_text("") == ()


def test_scan_rejects_non_string() -> None:
    with pytest.raises(pf.PrivacyFenceError):
        pf.scan_text(None)  # type: ignore[arg-type]


def test_scan_credit_card_requires_luhn() -> None:
    assert pf.scan_text("order 1234 5678 9012 3456 pending") == ()


# --- taint tracking ---------------------------------------------------------


def test_effective_level_taints_up_never_down() -> None:
    assert pf.effective_content_level(visibility=pf.RepoVisibility.PUBLIC) is Level.PUBLIC
    assert pf.effective_content_level(visibility=pf.RepoVisibility.PRIVATE) is Level.INTERNAL
    assert pf.effective_content_level(visibility=pf.RepoVisibility.UNKNOWN) is Level.INTERNAL
    assert (
        pf.effective_content_level(visibility=pf.RepoVisibility.PUBLIC, base_level=Level.SENSITIVE) is Level.SENSITIVE
    )
    secret = pf.scan_text("AKIAIOSFODNN7EXAMPLE")  # pragma: allowlist secret
    assert pf.effective_content_level(visibility=pf.RepoVisibility.PUBLIC, findings=secret) is Level.SENSITIVE
    pii = pf.scan_text("mail jane@example.com")
    assert pf.effective_content_level(visibility=pf.RepoVisibility.PUBLIC, findings=pii) is Level.INTERNAL


def test_taint_envelope_upgrades_and_preserves_hops() -> None:
    from private_mode import stamp_envelope

    env = stamp_envelope(Level.PUBLIC)
    tainted = pf.taint_envelope_for_content(
        env,
        visibility=pf.RepoVisibility.PRIVATE,
        findings=pf.scan_text("AKIAIOSFODNN7EXAMPLE"),  # pragma: allowlist secret
    )
    assert tainted.level is Level.SENSITIVE
    assert tainted.epoch > env.epoch
    assert pf.taint_envelope_for_content(env, visibility=pf.RepoVisibility.PUBLIC).level is Level.PUBLIC


# --- provider access decision (fail closed) ---------------------------------


def test_public_content_may_go_to_any_known_provider() -> None:
    d = pf.evaluate_provider_access(_LOGGING, visibility=pf.RepoVisibility.PUBLIC)
    assert d.allowed is True
    assert d.reason_code == "ok"


def test_private_content_requires_explicit_private_ok() -> None:
    assert pf.evaluate_provider_access(_LOGGING, visibility=pf.RepoVisibility.PRIVATE).allowed is False
    assert pf.evaluate_provider_access(_PRIVATE_OK, visibility=pf.RepoVisibility.PRIVATE).allowed is True


def test_unknown_visibility_fails_closed_like_private() -> None:
    d = pf.evaluate_provider_access(_LOGGING, visibility=pf.RepoVisibility.UNKNOWN)
    assert d.allowed is False
    assert d.reason_code == "visibility_not_public"


def test_secret_content_denied_to_logging_provider_even_if_public_repo() -> None:
    findings = pf.scan_text("ghp_" + "a" * 36)
    d = pf.evaluate_provider_access(_LOGGING, visibility=pf.RepoVisibility.PUBLIC, findings=findings)
    assert d.allowed is False
    assert d.effective_level is Level.SENSITIVE
    assert pf.evaluate_provider_access(_PRIVATE_OK, visibility=pf.RepoVisibility.PUBLIC, findings=findings).allowed


def test_provider_claiming_private_ok_but_logging_is_denied() -> None:
    d = pf.evaluate_provider_access(_CLAIMS_PRIVATE_BUT_LOGS, visibility=pf.RepoVisibility.PRIVATE)
    assert d.allowed is False
    assert d.reason_code == "provider_not_private_ok"


def test_provider_without_privacy_declarations_fails_closed() -> None:
    """Pre-WP1 registry entries (no privacy attrs) are never private_ok."""
    bare = SimpleNamespace(dashboard_id="legacy")
    assert pf.provider_private_ok(bare) is False
    assert pf.evaluate_provider_access(bare, visibility=pf.RepoVisibility.PRIVATE).allowed is False
    assert pf.provider_private_ok(None) is False


def test_unknown_provider_denied_even_for_public_content() -> None:
    d = pf.evaluate_provider_access(None, visibility=pf.RepoVisibility.PUBLIC)
    assert d.allowed is False
    assert d.reason_code == "unknown_provider"


def test_assert_raises_with_reason_code_and_no_secret_echo() -> None:
    findings = pf.scan_text("AKIAIOSFODNN7EXAMPLE")  # pragma: allowlist secret
    with pytest.raises(pf.PrivacyFenceError) as excinfo:
        pf.assert_provider_may_receive(_LOGGING, visibility=pf.RepoVisibility.PUBLIC, findings=findings)
    assert excinfo.value.reason_code == "sensitive_content_not_private_ok"
    assert "AKIAIOSFODNN7EXAMPLE" not in str(excinfo.value)  # pragma: allowlist secret


# --- planner integration ----------------------------------------------------


def _availability(*ids: str):
    from agent_remediation import ProviderAvailability

    return {
        pid: ProviderAvailability(provider_id=pid, available=True, status="available", detail="ready") for pid in ids
    }


def _policy(**overrides):
    from agent_remediation import RemediationPolicy, WorkflowTypeRule

    kwargs = dict(
        auto_dispatch_on_failure=True,
        require_failure_summary=False,
        require_non_protected_branch=False,
        max_same_failure_attempts=3,
        attempt_window_hours=24,
        provider_order=("codex_cli",),
        enabled_providers=("codex_cli", "ollama"),
        default_provider="codex_cli",
        workflow_type_rules={
            "lint": WorkflowTypeRule(
                workflow_type="lint", label="Lint", match_terms=("lint",), dispatch_mode="auto", provider_id="codex_cli"
            ),
            "unknown": WorkflowTypeRule(workflow_type="unknown", label="Unclassified"),
        },
    )
    kwargs.update(overrides)
    return RemediationPolicy(**kwargs)


def _ctx(**overrides):
    from agent_remediation import FailureContext

    kwargs = dict(
        repository="foo/bar",
        workflow_name="lint",
        branch="main",
        failure_reason="ruff fail",
        log_excerpt="",
    )
    kwargs.update(overrides)
    return FailureContext(**kwargs)


def test_planner_allows_public_clean_content() -> None:
    from agent_remediation import plan_dispatch

    decision = plan_dispatch(
        _ctx(),
        policy=_policy(),
        availability=_availability("codex_cli"),
        attempts=[],
        privacy_context=pf.PrivacyContext(visibility=pf.RepoVisibility.PUBLIC),
    )
    assert decision.accepted is True
    assert decision.provider_id == "codex_cli"


def test_planner_blocks_private_repo_to_non_private_provider() -> None:
    from agent_remediation import plan_dispatch

    decision = plan_dispatch(
        _ctx(),
        policy=_policy(),
        availability=_availability("codex_cli"),
        attempts=[],
        privacy_context=pf.PrivacyContext(visibility=pf.RepoVisibility.PRIVATE),
    )
    assert decision.accepted is False
    assert "privacy fence" in decision.reason.lower()


def test_planner_blocks_secret_in_log_excerpt() -> None:
    from agent_remediation import plan_dispatch

    decision = plan_dispatch(
        _ctx(log_excerpt="leaked AKIAIOSFODNN7EXAMPLE"),  # pragma: allowlist secret
        policy=_policy(),
        availability=_availability("codex_cli"),
        attempts=[],
        privacy_context=pf.PrivacyContext(visibility=pf.RepoVisibility.PUBLIC),
    )
    assert decision.accepted is False
    assert "AKIAIOSFODNN7EXAMPLE" not in decision.reason  # pragma: allowlist secret


def test_planner_override_provider_is_not_silently_substituted() -> None:
    from agent_remediation import plan_dispatch

    decision = plan_dispatch(
        _ctx(),
        policy=_policy(),
        availability=_availability("codex_cli", "ollama"),
        attempts=[],
        provider_override="codex_cli",
        privacy_context=pf.PrivacyContext(visibility=pf.RepoVisibility.PRIVATE),
    )
    assert decision.accepted is False


def test_planner_without_privacy_context_keeps_legacy_behavior() -> None:
    from agent_remediation import plan_dispatch

    decision = plan_dispatch(_ctx(), policy=_policy(), availability=_availability("codex_cli"), attempts=[])
    assert decision.accepted is True
