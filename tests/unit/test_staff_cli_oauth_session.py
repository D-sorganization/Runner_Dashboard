"""OAuth session probes for staff CLI providers (#2170)."""

from __future__ import annotations

import json
import time
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import pytest
from staff.cli_oauth_session import (
    _find_expiry_epoch,
    _has_refresh_token,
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


def test_oauth_expired_in_file_detects_past_expiry(tmp_path: Path) -> None:
    cred = tmp_path / "oauth_creds.json"
    cred.write_text(json.dumps({"expiresAt": int((time.time() - 3600) * 1000)}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is True


def test_oauth_expired_in_file_false_when_future(tmp_path: Path) -> None:
    cred = tmp_path / "oauth_creds.json"
    cred.write_text(json.dumps({"expiresAt": int((time.time() + 3600) * 1000)}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is False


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
    (grok_home / "auth.json").write_text(
        json.dumps({"access_token": "sample", "expiresAt": int((time.time() + 3600) * 1000)}), encoding="utf-8"
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is True


def test_grok_oauth_session_alive_expired_without_refresh_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps({"access_token": "sample", "expiresAt": int((time.time() - 3600) * 1000)}), encoding="utf-8"
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, detail = provider_oauth_session_alive("grok")
    assert alive is False
    assert detail == "Grok OAuth token expired (auth.json)"


def test_grok_empty_auth_json_is_not_authenticated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is False
    assert oauth_last_refresh_epoch_for_provider("grok") is None


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"tokens": {"access_token": "", "refresh_token": None}},
        {"expiresAt": True},
        {"expiresAt": float("nan")},
        {"expiresAt": float("inf")},
        {"expiresAt": -5},
        {"expiresAt": "not-a-number"},
        {"expiresAt": 4102444800},
        {"unrelated": "value"},
    ],
)
def test_auth_json_without_credential_material_is_not_authenticated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: dict[str, object]
) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is False


@pytest.mark.parametrize("contents", ["", "{", "not json", "[]"])
@pytest.mark.parametrize("provider", ["grok", "codex"])
def test_malformed_auth_json_is_neither_alive_nor_fresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, provider: str, contents: str
) -> None:
    monkeypatch.setenv(f"{provider.upper()}_HOME", str(tmp_path))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    (tmp_path / "auth.json").write_text(contents, encoding="utf-8")
    alive, _detail = provider_oauth_session_alive(provider)
    assert alive is False
    assert oauth_last_refresh_epoch_for_provider(provider) is None


def test_expired_token_without_refresh_is_not_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(json.dumps({"access_token": "sample", "expiresAt": 1}), encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    assert oauth_last_refresh_epoch_for_provider("grok") is None


def test_expired_token_with_refresh_still_counts_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps({"access_token": "sample", "refresh_token": "sample", "expiresAt": 1}), encoding="utf-8"
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    assert oauth_last_refresh_epoch_for_provider("grok") is not None


def test_codex_empty_auth_json_is_not_authenticated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    (codex_home / "auth.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("codex")
    assert alive is False


@pytest.mark.parametrize(
    "relative",
    [
        Path("openbot-acp") / "antigravity-oauth-token",
        Path("antigravity-acp") / "antigravity-oauth-token",
        Path("antigravity-cli") / "antigravity-oauth-token",
    ],
)
def test_antigravity_live_oauth_token_path_supplies_freshest_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: Path
) -> None:
    """Issue #5537: current agy tokens live in antigravity-oauth-token, not legacy oauth_creds.json."""
    import os

    home = tmp_path / ".gemini"
    token_path = home / relative
    token_path.parent.mkdir(parents=True)
    old_ts = time.time() - 40 * 86400
    jetski = home / "antigravity-cli" / "jetski_state.pbtxt"
    jetski.parent.mkdir(parents=True, exist_ok=True)
    jetski.write_text("user_tier: true\n", encoding="utf-8")
    os.utime(jetski, (old_ts, old_ts))
    token_path.write_text(
        json.dumps(
            {
                "token": {
                    "access_token": "active-access",
                    "refresh_token": "active-refresh",
                    "expiry": "2099-01-01T00:00:00Z",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))
    refreshed = oauth_last_refresh_epoch_for_provider("antigravity")
    assert refreshed is not None and (time.time() - refreshed) < 60
    assert oauth_has_refresh_token_for_provider("antigravity") is True
    expiry = oauth_expiry_epoch_for_provider("antigravity")
    assert expiry is not None and expiry > time.time()


def test_grok_issuer_keyed_login_is_alive(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps({"https://auth.x.ai::client-1": {"key": "tok", "expires_at": "2100-01-01T00:00:00Z"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is True
    assert oauth_last_refresh_epoch_for_provider("grok") is not None


def test_grok_expired_client_does_not_mask_current_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    (grok_home / "auth.json").write_text(
        json.dumps(
            {
                "https://auth.x.ai::old": {"key": "old-tok", "expires_at": "2000-01-01T00:00:00Z"},
                "https://auth.x.ai::new": {"key": "new-tok", "expires_at": "2100-01-01T00:00:00Z"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, detail = provider_oauth_session_alive("grok")
    assert alive is True, detail


def test_oversized_integer_timestamp_does_not_raise(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    auth = grok_home / "auth.json"
    auth.write_text('{"access_token": "tok", "expiresAt": ' + "9" * 5000 + "}", encoding="utf-8")
    monkeypatch.setenv("GROK_HOME", str(grok_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    alive, _detail = provider_oauth_session_alive("grok")
    assert alive is False
    assert oauth_last_refresh_epoch_for_provider("grok") is None
    assert oauth_expiry_epoch_for_provider("grok") is None
    assert oauth_expired_in_file(auth) is False


def test_antigravity_settings_json_alone_is_not_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".gemini"
    home.mkdir()
    (home / "settings.json").write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))
    assert oauth_last_refresh_epoch_for_provider("antigravity") is None


def test_antigravity_empty_oauth_token_file_is_not_fresh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / ".gemini"
    token_path = home / "openbot-acp" / "antigravity-oauth-token"
    token_path.parent.mkdir(parents=True)
    token_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))
    assert oauth_last_refresh_epoch_for_provider("antigravity") is None


def test_iso_expiry_rejects_bool_nan_inf_and_naive_timestamps(tmp_path: Path) -> None:
    cred = tmp_path / "oauth_creds.json"
    cred.write_text(json.dumps({"expiresAt": True}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is False
    cred.write_text(json.dumps({"expiresAt": float("nan")}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is False
    cred.write_text(json.dumps({"expiresAt": float("inf")}), encoding="utf-8")
    assert oauth_expired_in_file(cred) is False
    assert _find_expiry_epoch({"expiry": "2099-01-01T00:00:00"}) is None
    parsed = _find_expiry_epoch({"expiry": "2099-01-01T00:00:00Z"})
    assert parsed is not None and parsed > time.time()


def test_antigravity_active_cli_oauth_path_supplies_freshest_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    home = tmp_path / ".gemini"
    agy_dir = home / "antigravity-cli"
    agy_dir.mkdir(parents=True)
    old_ts = time.time() - 40 * 86400
    legacy = home / "oauth_creds.json"
    legacy.write_text(json.dumps({"refreshToken": "legacy-token"}), encoding="utf-8")
    os.utime(legacy, (old_ts, old_ts))
    jetski = agy_dir / "jetski_state.pbtxt"
    jetski.write_text("user_tier: true\n", encoding="utf-8")
    os.utime(jetski, (old_ts, old_ts))
    active = agy_dir / "oauth_creds.json"
    active.write_text(json.dumps({"refreshToken": "active-token"}), encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))
    refreshed = oauth_last_refresh_epoch_for_provider("antigravity")
    assert refreshed is not None and (time.time() - refreshed) < 60
    assert oauth_has_refresh_token_for_provider("antigravity") is True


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
    import os

    if os.name == "posix":
        assert (home_cred.stat().st_mode & 0o777) == 0o600


def test_antigravity_jetski_state_overrides_stale_oauth_creds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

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
    import importlib
    from unittest.mock import Mock

    import cache_utils

    from staff import cli_oauth_session, probe_swr
    from staff import provider_auth_preflight as preflight

    # A prior server-importing test can leave the conftest OAuth stub bound in
    # preflight's globals; reload so this test exercises the real probe chain.
    cli_oauth_session = importlib.reload(cli_oauth_session)
    monkeypatch.setattr(preflight, "provider_oauth_session_alive", cli_oauth_session.provider_oauth_session_alive)

    monkeypatch.setattr(cache_utils, "_main_cache", cache_utils.Cache())
    monkeypatch.setattr(probe_swr, "_last_known", {})
    probe_swr.forget("cli_oauth:claude")
    probe_swr.forget("cli_oauth:antigravity")
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(tmp_path))
    monkeypatch.setattr(preflight, "_skip_live_provider_auth_probe", lambda: False)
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


def test_antigravity_expiry_uses_freshest_token_not_first_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Issue #5537: a leftover expired token must not mask a current one."""
    home = tmp_path / ".gemini"
    for folder, expiry in (("openbot-acp", "2020-01-01T00:00:00Z"), ("antigravity-cli", "2099-01-01T00:00:00Z")):
        token = home / folder / "antigravity-oauth-token"
        token.parent.mkdir(parents=True)
        payload = {"token": {"access_token": "a", "refresh_token": "r", "expiry": expiry}}
        token.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("ANTIGRAVITY_HOME", str(home))

    expiry_epoch = oauth_expiry_epoch_for_provider("antigravity")

    assert expiry_epoch is not None and expiry_epoch > time.time()


def test_oversized_integer_expiry_is_no_expiry_evidence_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #5537: a credential expiry too large for float must not crash the probe."""
    codex_home = tmp_path / ".codex"
    codex_home.mkdir()
    oversized = "1" + "0" * 400
    (codex_home / "auth.json").write_text(
        '{"tokens": {"access_token": "sample"}, "expiresAt": ' + oversized + "}", encoding="utf-8"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.delenv("STAFF_E2E_HERMETIC", raising=False)

    assert _find_expiry_epoch({"expiresAt": 10**400}) is None
    assert _find_expiry_epoch({"expiresAt": "9" * 400}) is None
    alive, _detail = provider_oauth_session_alive("codex")
    assert alive is True


def test_oversized_integer_refresh_is_no_freshness_evidence_not_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    grok_home = tmp_path / ".grok"
    grok_home.mkdir()
    oversized = "1" + "0" * 400
    (grok_home / "auth.json").write_text(
        '{"access_token": "sample", "refreshed_at": ' + oversized + "}", encoding="utf-8"
    )
    monkeypatch.setenv("GROK_HOME", str(grok_home))

    refreshed = oauth_last_refresh_epoch_for_provider("grok")

    # mtime still counts; the oversized hint must be ignored, not crash.
    assert refreshed is not None and refreshed < time.time() + 60
