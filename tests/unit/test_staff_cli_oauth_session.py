"""OAuth session probes for staff CLI providers (#2170)."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import pytest
from staff.cli_oauth_session import (
    _expiry_epoch_from_value,
    _file_expiry_or_zero,
    _has_refresh_token,
    antigravity_has_token_file,
    antigravity_oauth_session_alive,
    claude_oauth_session_alive,
    invalidate_oauth_probe_cache,
    oauth_expired_in_file,
    oauth_expiry_epoch_for_provider,
    oauth_has_refresh_token_for_provider,
    oauth_last_refresh_epoch_for_provider,
    provider_oauth_session_alive,
    resolve_claude_config_dir,
)

pytestmark = pytest.mark.unit
_SAMPLE_VALUE = "sample"


def test_oauth_expired_in_file_detects_past_expiry(tmp_path: Path) -> None:
    cred = tmp_path / "oauth_creds.json"
    cred.write_text(json.dumps({"expiresAt": int((time.time() - 3600) * 1000)}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is True


def test_oauth_expired_in_file_false_when_future(tmp_path: Path) -> None:
    cred = tmp_path / "oauth_creds.json"
    cred.write_text(json.dumps({"expiresAt": int((time.time() + 3600) * 1000)}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is False


@pytest.mark.parametrize(
    "contents",
    [b'{"expiresAt":' + b"9" * 5000 + b"}", b"\xff\xfe"],
    ids=["huge-integer", "invalid-encoding"],
)
def test_unreadable_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: bytes) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    cred = tmp_path / ".credentials.json"
    cred.write_bytes(contents)
    assert oauth_expired_in_file(cred) is False
    assert _file_expiry_or_zero(cred) == 0.0
    assert oauth_last_refresh_epoch_for_provider("claude") is None
    assert oauth_expiry_epoch_for_provider("claude") is None


@pytest.mark.parametrize(
    "contents",
    [
        '{"a":' * 2000 + "1" + "}" * 2000,
        '{"arr":' + "[" * 2000 + "1" + "]" * 2000 + "}",
        '{"arr":' + "[" * 5000 + "1" + "]" * 5000 + "}",
    ],
    ids=["deep-dict", "deep-array", "very-deep-array"],
)
def test_deeply_nested_credentials_do_not_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, contents: str) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    cred = tmp_path / ".credentials.json"
    cred.write_text(contents, encoding="utf-8")
    auth = tmp_path / "auth.json"
    auth.write_text(contents, encoding="utf-8")
    assert oauth_expired_in_file(cred) is False
    assert _file_expiry_or_zero(cred) == 0.0
    assert _has_refresh_token(cred) is False
    # Claude freshness falls back to file mtime when the JSON parses but
    # carries no refresh hint; the contract here is only that nothing raises.
    claude_refresh = oauth_last_refresh_epoch_for_provider("claude")
    assert claude_refresh is None or isinstance(claude_refresh, float)
    assert oauth_expiry_epoch_for_provider("claude") is None
    assert oauth_last_refresh_epoch_for_provider("codex") is None
    assert oauth_last_refresh_epoch_for_provider("grok") is None
    assert oauth_expiry_epoch_for_provider("codex") is None
    assert oauth_expiry_epoch_for_provider("grok") is None
    assert provider_oauth_session_alive("codex")[0] is False
    assert provider_oauth_session_alive("grok")[0] is False


def test_resolve_claude_config_dir_prefers_runner_dashboard_seat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    seat = tmp_path / ".config" / "runner-dashboard" / "claude"
    seat.mkdir(parents=True)
    (seat / ".credentials.json").write_text("{}", encoding="utf-8")
    with patch("staff.cli_oauth_session.Path.home", return_value=tmp_path):
        assert resolve_claude_config_dir() == seat


AGY_AUTH_TIMEOUT_OUTPUT = (
    "Authentication required. Please visit the URL to log in... "
    "Waiting for authentication (timeout 60s)\n"
    "Error: authentication timed out\n"
)


@pytest.mark.parametrize("signed_in", [True, False])
def test_antigravity_145_probes_authenticated_models(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    """Replay native CLI 1.4.5: auth status is invalid even after Google sign-in."""
    home = tmp_path / ".gemini"
    home.mkdir()
    (home / "settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))

    def fake_run(cmd: list[str], **kwargs: object) -> CompletedProcess[str]:
        if cmd[1:] == ["auth", "status"]:
            return CompletedProcess(
                cmd, 1, "", "Prompts are read only from -p/--print, -i/--prompt-interactive, or stdin"
            )
        assert cmd == ["/usr/bin/agy", "models"]
        assert kwargs["capture_output"] is True
        assert kwargs["timeout"] == 30.0
        return CompletedProcess(cmd, 0, "gemini-3.8-flash-high" if signed_in else "Not signed in", "")

    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session.subprocess.run", fake_run):
        alive, _detail = antigravity_oauth_session_alive("/usr/bin/agy")
    assert alive is signed_in


CLAUDE_AUTH_EXPIRED_OUTPUT = (
    "Authentication expired. Please run CLAUDE_CONFIG_DIR=~/.config/runner-dashboard/claude claude auth login\n"
)


def test_antigravity_probe_treats_auth_timeout_as_expired(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".gemini"
    home.mkdir()
    (home / "settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))

    def _fake_run(*_args: object, **_kwargs: object) -> CompletedProcess[str]:
        return CompletedProcess(args=["agy", "models"], returncode=1, stdout="", stderr=AGY_AUTH_TIMEOUT_OUTPUT)

    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session.subprocess.run", _fake_run):
        alive, detail = antigravity_oauth_session_alive("/usr/bin/agy")
    assert alive is False
    assert "authentication timed out" in detail.lower()


def test_antigravity_cold_probe_has_time_to_list_models(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Replay post-deploy cold startup exceeding the generic eight-second deadline."""
    home = tmp_path / ".gemini"
    home.mkdir()
    (home / "settings.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))

    def cold_start(cmd: list[str], **kwargs: object) -> CompletedProcess[str]:
        if kwargs["timeout"] == 8.0:
            raise TimeoutExpired(cmd, 8.0)
        assert kwargs["timeout"] == 30.0
        return CompletedProcess(cmd, 0, "gemini-3.8-flash-high", "")

    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session.subprocess.run", cold_start):
        assert antigravity_oauth_session_alive("/usr/bin/agy") == (True, "OAuth session active")


def test_claude_probe_treats_auth_expired_message_as_dead(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "claude"
    cfg.mkdir()
    (cfg / ".credentials.json").write_text(
        json.dumps({"expiresAt": int((time.time() + 7200) * 1000)}), encoding="utf-8"
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))

    def _fake_run(*_args: object, **_kwargs: object) -> CompletedProcess[str]:
        return CompletedProcess(
            args=["claude", "auth", "status"], returncode=1, stdout="", stderr=CLAUDE_AUTH_EXPIRED_OUTPUT
        )

    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session.subprocess.run", _fake_run):
        alive, _detail = claude_oauth_session_alive("/usr/bin/claude")
    assert alive is False


def test_provider_oauth_session_alive_unknown_provider_is_ok() -> None:
    assert provider_oauth_session_alive("ollama") == (True, "")


def test_grok_oauth_session_alive_no_auth_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROK_HOME", str(tmp_path / "no-login"))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, detail = provider_oauth_session_alive("grok")
    assert alive is False
    assert detail == "no Grok auth.json"


def test_grok_oauth_session_alive_with_auth_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text('{"access_token":"sample","expiresAt":4102444800000}', encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is True


def test_grok_oauth_session_alive_expired_without_refresh_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text('{"access_token":"sample","expiresAt":1}', encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, detail = provider_oauth_session_alive("grok")
    assert alive is False
    assert detail == "Grok OAuth token expired (auth.json)"


def test_grok_oauth_expiry_epoch_reads_auth_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    expiry = int((time.time() + 7200) * 1000)
    (grok_home / "auth.json").write_text(json.dumps({"expiresAt": expiry}), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    epoch = oauth_expiry_epoch_for_provider("grok")
    assert epoch is not None
    assert abs(epoch - expiry / 1000.0) < 1.0


def test_claude_setup_token_env_counts_as_alive_without_credentials_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """hub-a durable seat: CLAUDE_CODE_OAUTH_TOKEN only (no .credentials.json)."""
    cfg = tmp_path / "empty-claude-seat"
    cfg.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "setup-token-seat-secret")
    assert not (cfg / ".credentials.json").is_file()

    def _probe_must_not_run(*_args: object, **_kwargs: object) -> CompletedProcess[str]:
        raise AssertionError("subprocess must not run when setup-token env is configured")

    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session.subprocess.run", _probe_must_not_run):
        alive, detail = claude_oauth_session_alive("/usr/bin/claude")
        via_provider, provider_detail = provider_oauth_session_alive("claude")

    assert alive is True
    assert via_provider is True
    assert "setup-token-seat-secret" not in detail
    assert "setup-token-seat-secret" not in provider_detail
    assert "setup-token" in detail.lower() or "oauth" in detail.lower()


def test_claude_expired_with_refresh_token_refreshes_and_syncs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    seat = tmp_path / ".config" / "runner-dashboard" / "claude"
    home_claude = tmp_path / ".claude"
    seat.mkdir(parents=True)
    home_claude.mkdir(parents=True)
    seat_cred = seat / ".credentials.json"
    home_cred = home_claude / ".credentials.json"
    expired_ms = int((time.time() - 600) * 1000)
    fresh_ms = int((time.time() + 8 * 3600) * 1000)
    seat_cred.write_text(
        json.dumps({"claudeAiOauth": {"expiresAt": expired_ms, "refreshToken": "rt-valid"}}),
        encoding="utf-8",
    )
    assert _has_refresh_token(seat_cred) is True
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:] == ["-p", "ok", "--max-turns", "1"]:
            assert kwargs.get("timeout") == 25.0
            seat_cred.write_text(
                json.dumps({"claudeAiOauth": {"expiresAt": fresh_ms, "refreshToken": "rt-valid"}}),
                encoding="utf-8",
            )
            return CompletedProcess(cmd, 0, "ok", "")
        return CompletedProcess(cmd, 0, "authenticated", "")

    import cache_utils

    from staff import probe_swr

    monkeypatch.setattr(cache_utils, "_main_cache", cache_utils.Cache())
    monkeypatch.setattr(probe_swr, "_last_known", {})
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    (tmp_path / "oauth_creds.json").write_text("{}", encoding="utf-8")
    probe_swr.store("cli_oauth:claude", (False, "expired"))
    with (
        patch("staff.cli_oauth_session.Path.home", return_value=tmp_path),
        patch("staff.cli_oauth_session.subprocess.run", fake_run),
    ):
        assert oauth_has_refresh_token_for_provider("claude") is True
        assert antigravity_oauth_session_alive("/usr/bin/agy")[0]
        alive, _detail = claude_oauth_session_alive("/usr/bin/claude")
        assert antigravity_oauth_session_alive("/usr/bin/agy")[0]
    # A Claude refresh must not force a second blocking probe of a healthy seat.
    assert calls.count(["/usr/bin/agy", "models"]) == 1
    assert alive is True
    assert ["/usr/bin/claude", "-p", "ok", "--max-turns", "1"] in calls
    assert home_cred.is_file()
    if sys.platform != "win32":  # NTFS does not preserve POSIX mode bits.
        assert (home_cred.stat().st_mode & 0o777) == 0o600


def test_antigravity_jetski_state_overrides_stale_oauth_creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".gemini"
    agy_dir = home / "antigravity-cli"
    agy_dir.mkdir(parents=True)
    oauth_file = home / "oauth_creds.json"
    oauth_file.write_text(json.dumps({"expiresAt": int((time.time() - 86400) * 1000)}), encoding="utf-8")
    old_ts = time.time() - 131 * 86400
    os.utime(oauth_file, (old_ts, old_ts))
    jetski = agy_dir / "jetski_state.pbtxt"
    jetski.write_text("user_tier: true\n", encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))

    invalidate_oauth_probe_cache()
    with patch(
        "staff.cli_oauth_session.subprocess.run",
        return_value=CompletedProcess(["/usr/bin/agy", "models"], 0, "gemini-3.8-flash-high", ""),
    ):
        alive, _detail = antigravity_oauth_session_alive("/usr/bin/agy")
    assert alive is True
    refreshed = oauth_last_refresh_epoch_for_provider("antigravity")
    assert refreshed is not None and (time.time() - refreshed) < 60


async def test_claude_near_expiry_refresh_runs_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 25 s ``claude -p`` refresh must not freeze every request on the loop."""
    import threading

    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    seat = tmp_path / ".config" / "runner-dashboard" / "claude"
    seat.mkdir(parents=True)
    near_expiry_ms = int((time.time() + 600) * 1000)  # inside the 30 min refresh skew, not yet expired
    (seat / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"expiresAt": near_expiry_ms, "refreshToken": "rt-valid"}}),
        encoding="utf-8",
    )
    refresh_threads: list[str] = []
    refreshed = threading.Event()

    def fake_run(cmd: list[str], **_kwargs: object) -> CompletedProcess[str]:
        if cmd[1:] == ["-p", "ok", "--max-turns", "1"]:
            refresh_threads.append(threading.current_thread().name)
            time.sleep(0.5)
            refreshed.set()
            return CompletedProcess(cmd, 0, "ok", "")
        return CompletedProcess(cmd, 0, "authenticated", "")

    invalidate_oauth_probe_cache()
    with (
        patch("staff.cli_oauth_session.Path.home", return_value=tmp_path),
        patch("staff.cli_oauth_session.subprocess.run", fake_run),
    ):
        started = time.perf_counter()
        alive, _detail = claude_oauth_session_alive("/usr/bin/claude")
        elapsed = time.perf_counter() - started
        assert refreshed.wait(2.0)
    assert alive is True
    assert elapsed < 0.25, f"refresh blocked the event loop for {elapsed:.3f}s"
    assert refresh_threads and refresh_threads[0] != threading.current_thread().name


@pytest.mark.parametrize(
    ("provider", "filename"), [("claude", ".credentials.json"), ("antigravity", "oauth_creds.json")]
)
@pytest.mark.parametrize("recovery_only", [True, False])
def test_renewed_seat_rechecked_despite_recent_cli_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, provider: str, filename: str, recovery_only: bool
) -> None:
    """A dispatch just before login can cache a refusal across the next scheduled check."""
    from unittest.mock import Mock

    import cache_utils

    from staff import cli_oauth_session, probe_swr
    from staff import provider_auth_preflight as preflight

    monkeypatch.setattr(cache_utils, "_main_cache", cache_utils.Cache())
    monkeypatch.setattr(probe_swr, "_last_known", {})
    probe_swr.forget(f"cli_oauth:{provider}")
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    monkeypatch.setattr(preflight, "_skip_live_provider_auth_probe", lambda: False)
    # The autouse hermetic stub may still be active in multi-file runs; these
    # tests exercise the real probe, so restore the imported functions.
    monkeypatch.setattr(preflight, "provider_oauth_session_alive", provider_oauth_session_alive)
    monkeypatch.setattr(cli_oauth_session, "provider_oauth_session_alive", provider_oauth_session_alive)
    monkeypatch.setattr(cli_oauth_session, "claude_oauth_session_alive", claude_oauth_session_alive)
    monkeypatch.setattr(cli_oauth_session, "antigravity_oauth_session_alive", antigravity_oauth_session_alive)
    monkeypatch.setattr(preflight, "_PROBE_PROVIDERS", (provider,))
    monkeypatch.setattr("staff.credential_mirror_health.probe_credential_mirror_health", lambda: {})
    monkeypatch.setattr(preflight, "_cache", {"checked_at": None, "providers": {}})
    probe = Mock(side_effect=[(False, "signed out"), (True, "signed in")])
    monkeypatch.setattr(cli_oauth_session, "_run_probe", probe)
    credential = tmp_path / filename
    credential.write_text("{}", encoding="utf-8")
    first = preflight.run_preflight_and_cache("local")
    assert preflight.unhealthy_providers(first) == {provider}
    assert not cli_oauth_session.provider_oauth_session_alive(provider)[0]
    assert probe.call_count == 1

    other = "antigravity" if provider == "claude" else "claude"
    probe_swr.store(f"cli_oauth:{other}", (True, "active"))
    credential.write_text('{"expiresAt": 4102444800000}', encoding="utf-8")
    recovered = preflight.run_preflight_and_cache("local", recovery_only=recovery_only)

    assert recovered["providers"][provider]["status"] == "ok"
    assert cli_oauth_session.provider_oauth_session_alive(provider)[0]
    assert probe.call_count == 2
    assert cache_utils.cache_get(f"cli_oauth:{other}", 60) == (True, "active")


@pytest.mark.parametrize("provider", ["grok", "codex"])
@pytest.mark.parametrize(
    "contents",
    [
        "{}",
        "{",
        "[]",
        '{"expiresAt": 4102444800, "updated_at": 4102444700}',
        '{"access_token": "   ", "refreshToken": false}',
        '{"tokens": {"account_id": "sample"}}',
        json.dumps({"api_key": _SAMPLE_VALUE}),
        '{"key":"sample"}',
        '{"https://auth.x.ai::":{"key":"sample"}}',
        '{"https://example.org::client":{"key":"sample"}}',
        '{"https://auth.x.ai::client":{"key":" ","refresh_token":false}}',
        '{"https://auth.x.ai::client":{"key":"sample","expires_at":"2000-01-01T00:00:00Z"}}',
        '{"access_token":"sample","expires_at":0}',
        '{"access_token":"sample","expires_at":"1970-01-01T00:00:00Z"}',
        '{"access_token":"sample","expires_at":"bad-date"}',
        json.dumps({"access_token": _SAMPLE_VALUE, "expires_at": "9" * 400}),
        pytest.param('{"access_token":"sample","expires_at":' + "9" * 5000 + "}", id="huge-integer"),
    ],
)
def test_invalid_cli_login_is_neither_alive_nor_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, contents: str
) -> None:
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    monkeypatch.setenv(f"{provider.upper()}_HOME", str(tmp_path))
    (tmp_path / "auth.json").write_text(contents, encoding="utf-8")
    assert oauth_last_refresh_epoch_for_provider(provider) is None
    alive, detail = provider_oauth_session_alive(provider)
    assert not alive and "auth.json" in detail
    assert _SAMPLE_VALUE not in detail


_OLD_CLIENT = {"https://auth.x.ai::old": {"key": _SAMPLE_VALUE, "expires_at": "2000-01-01T00:00:00Z"}}
_VALID_LOGINS: list[tuple[str, dict[str, object], int | None]] = [
    ("codex", {"tokens": {"access_token": _SAMPLE_VALUE}}, None),
    ("grok", {"accessToken": _SAMPLE_VALUE}, None),
    ("grok", {"refresh_token": _SAMPLE_VALUE, "expiresAt": 1}, 1),
]
for field in ("key", "refresh_token"):
    current: dict[str, object] = {
        "https://auth.x.ai::current": {field: _SAMPLE_VALUE, "expires_at": "2100-01-01T01:00:00+01:00"}
    }
    _VALID_LOGINS.extend([("grok", current, 4102444800), ("grok", _OLD_CLIENT | current, 4102444800)])


@pytest.mark.parametrize(("provider", "login", "expiry"), _VALID_LOGINS)
def test_valid_cli_login_retains_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, login: dict[str, object], expiry: int | None
) -> None:
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    monkeypatch.setenv(f"{provider.upper()}_HOME", str(tmp_path))
    auth = tmp_path / "auth.json"
    auth.write_text(json.dumps(login), encoding="utf-8")
    assert provider_oauth_session_alive(provider)[0]
    assert oauth_expiry_epoch_for_provider(provider) == expiry
    assert oauth_last_refresh_epoch_for_provider(provider) == auth.stat().st_mtime


@pytest.mark.parametrize("directory", ["openbot-acp", "antigravity-acp", "antigravity-cli"])
def test_antigravity_freshest_valid_token_wins(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    legacy = tmp_path / "oauth_creds.json"
    legacy.write_text('{"refresh_token": "legacy"}', encoding="utf-8")
    os.utime(legacy, (1000000000, 1000000000))
    active = tmp_path / directory / "antigravity-oauth-token"
    active.parent.mkdir()
    active.write_text('{"access_token": "sample"}', encoding="utf-8")
    os.utime(active, (1500000000, 1500000000))
    assert oauth_last_refresh_epoch_for_provider("antigravity") == 1500000000
    active.write_text('{"access_token":"expired","expiresAt":1}', encoding="utf-8")
    assert oauth_last_refresh_epoch_for_provider("antigravity") == 1000000000
    (tmp_path / "settings.json").write_text('{"theme": "dark"}', encoding="utf-8")
    active.write_text('{"updated_at": 4102444700}', encoding="utf-8")
    assert oauth_last_refresh_epoch_for_provider("antigravity") == 1000000000


@pytest.mark.parametrize("signed_in", [True, False])
@pytest.mark.parametrize("directory", ["openbot-acp", "antigravity-acp"])
@pytest.mark.parametrize("token_field", ["access_token", "refresh_token"])
@pytest.mark.parametrize(
    "legacy_data",
    [b'{"access_token":"old","expiresAt":1}', b"\xff", b'{"expiry":' + b"9" * 5000 + b"}"],
    ids=["expired", "invalid-encoding", "oversized-integer"],
)
def test_preflight_separates_active_agy_from_empty_grok(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    signed_in: bool,
    legacy_data: bytes,
    token_field: str,
    directory: str,
) -> None:
    from staff import cli_oauth_session
    from staff import provider_auth_preflight as preflight

    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    monkeypatch.setenv("GROK_HOME", str(tmp_path))
    monkeypatch.setattr(preflight, "provider_oauth_session_alive", provider_oauth_session_alive)
    monkeypatch.setattr(cli_oauth_session, "provider_oauth_session_alive", provider_oauth_session_alive)
    monkeypatch.setattr(cli_oauth_session, "antigravity_oauth_session_alive", antigravity_oauth_session_alive)
    monkeypatch.setattr(preflight, "_PROBE_PROVIDERS", ("grok", "antigravity"))
    monkeypatch.setattr("staff.credential_mirror_health.probe_credential_mirror_health", lambda: {})
    (tmp_path / "auth.json").write_text("{}", encoding="utf-8")
    legacy = tmp_path / "oauth_creds.json"
    legacy.write_bytes(legacy_data)
    os.utime(legacy, (1000000000, 1000000000))
    active = tmp_path / directory / "antigravity-oauth-token"
    active.parent.mkdir()
    active.write_text(json.dumps({token_field: _SAMPLE_VALUE}), encoding="utf-8")
    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session._run_probe", return_value=(signed_in, "checked")) as probe:
        rows = preflight.probe_local_provider_auth()["providers"]
        assert antigravity_oauth_session_alive() == (signed_in, "checked")
        assert probe.call_args.args[0] == ["agy", "models"]
    assert oauth_expiry_epoch_for_provider("antigravity") is None
    assert rows["grok"]["status"] == "expired"
    assert "last_refresh_at" not in rows["grok"]
    assert rows["antigravity"]["status"] == ("ok" if signed_in else "expired")
    assert rows["antigravity"]["days_since_refresh"] == 0


@pytest.mark.parametrize("suffix", ["", "-unified"])
def test_nested_agy_token_only_login(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    active = tmp_path / "antigravity-cli" / f"antigravity-oauth-token{suffix}"
    active.parent.mkdir()
    token = {"access_token": _SAMPLE_VALUE, "expiry": "2100-01-01T00:00:00Z"}
    active.write_text(json.dumps({"auth_method": "consumer", "token": token}), encoding="utf-8")
    assert antigravity_has_token_file(tmp_path)
    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session._run_probe", return_value=(True, "checked")) as probe:
        assert antigravity_oauth_session_alive()[0]
        probe.assert_called_once()
    assert oauth_last_refresh_epoch_for_provider("antigravity") == active.stat().st_mtime
    token["expiry"] = "2000-01-01T00:00:00Z"
    active.write_text(json.dumps({"token": token}), encoding="utf-8")
    assert not antigravity_has_token_file(tmp_path)
    assert oauth_last_refresh_epoch_for_provider("antigravity") is None


def test_current_nested_agy_login_clears_stale_legacy_alert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from staff import provider_auth_preflight as preflight

    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    monkeypatch.setattr(preflight, "_PROBE_PROVIDERS", ("antigravity",))
    monkeypatch.setattr("staff.credential_mirror_health.probe_credential_mirror_health", lambda: {})
    legacy = tmp_path / "oauth_creds.json"
    legacy.write_text('{"refresh_token":"legacy"}', encoding="utf-8")
    old = time.time() - 35 * 86400
    os.utime(legacy, (old, old))
    active = tmp_path / "openbot-acp" / "antigravity-oauth-token"
    active.parent.mkdir()
    invalidate_oauth_probe_cache()
    with patch("staff.cli_oauth_session._run_probe", return_value=(True, "checked")):
        before = preflight.probe_local_provider_auth()["providers"]["antigravity"]
        assert before["status"] == "stale" and before["days_since_refresh"] == 35
        active.write_text('{"auth_method":"consumer","token":{"refresh_token":"sample"}}', encoding="utf-8")
        after = preflight.probe_local_provider_auth()["providers"]["antigravity"]
        assert after["status"] == "ok" and after["days_since_refresh"] == 0


@pytest.mark.parametrize(
    "raw", [True, False, float("nan"), float("inf"), float("-inf"), None, "", "   ", "not-a-date", [], {}, 0, -1]
)
def test_expiry_epoch_rejects_bool_nonfinite_and_garbage(raw: object) -> None:
    assert _expiry_epoch_from_value(raw) is None


def test_expiry_epoch_parses_rfc3339_and_digit_strings() -> None:
    future = int(time.time()) + 3600
    rendered = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(future))
    assert _expiry_epoch_from_value(rendered) == pytest.approx(future, abs=1.0)
    assert _expiry_epoch_from_value(str(future)) == float(future)
    assert _expiry_epoch_from_value(future * 1000) == float(future)
