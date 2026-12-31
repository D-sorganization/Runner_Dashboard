"""Failing-first tests for HMAC Windows-relay assertion (#5530, Option A)."""

from __future__ import annotations

import ast
import hashlib
import hmac
import math
import subprocess
import time
from pathlib import Path

import pytest
import tailnet_identity
import tailnet_wsl_proxy
from starlette.requests import Request

SECRET = "x" * 48
LOGIN = "user@example.com"
REMOTE = "100.64.0.20"


def _sign(login: str, remote_ip: str, ts: int, secret: str = SECRET) -> str:
    return hmac.new(secret.encode("ascii"), f"{ts}|{login}|{remote_ip}".encode(), hashlib.sha256).hexdigest()


def _req(peer_ip: str = "127.0.0.1", headers: dict[str, str] | None = None) -> Request:
    raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/api/status",
        "headers": raw,
        "client": (REMOTE, 54321),
        "server": ("127.0.0.1", 8321),
        "rd.transport_peer": peer_ip,
        "rd.transport_peer_port": 54321,
    }
    return Request(scope)


def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    for k, v in {
        "WSL_DISTRO_NAME": "Ubuntu",
        "DASHBOARD_TAILSCALE_AUTH": "1",
        "DASHBOARD_TAILSCALE_WSL_WHOIS": "1",
        "DASHBOARD_TAILSCALE_LOGINS": LOGIN,
        "DASHBOARD_TAILSCALE_SELF_IPS": "100.64.0.10",
        "DASHBOARD_TAILSCALE_PROXY_SECRET": SECRET,
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DASHBOARD_TAILSCALE_DIRECT_ALLOW", raising=False)


def _headers(now: int) -> dict[str, str]:
    return {"Tailscale-User-Login": LOGIN, "X-RD-Proxy-Ts": str(now), "X-RD-Proxy-Auth": _sign(LOGIN, REMOTE, now)}


def _whois_ok(argv: list[str], timeout_s: float = 2.0, timeout: float | None = None) -> str:
    return '{"UserProfile":{"LoginName":"user@example.com"}}'


def _verify(**over: object) -> str | None:
    now = int(time.time())
    kw: dict[str, object] = {
        "login": LOGIN,
        "resolved_host": REMOTE,
        "ts_header": str(now),
        "sig_header": _sign(LOGIN, REMOTE, now),
        "secret": SECRET,
        "now_epoch": now,
    }
    kw.update(over)
    return tailnet_wsl_proxy.verify_wsl_proxy_assertion(**kw)  # type: ignore[arg-type]


def test_spoofed_loopback_headers_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    assert tailnet_identity.tailnet_principal(_req(headers={"Tailscale-User-Login": LOGIN})) is None


def test_valid_assertion_behind_windows_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_wsl_proxy, "run_windows_cli", _whois_ok)
    result = tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time()))))
    assert result is not None and result.id == f"tailscale:{LOGIN}"


def test_forged_record_whois_login_mismatch_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(
        tailnet_wsl_proxy,
        "run_windows_cli",
        lambda a, timeout_s=2.0, timeout=None: '{"UserProfile":{"LoginName":"evil@example.com"}}',
    )
    assert _verify() is None


def test_whois_timeout_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)

    def _boom(argv: list[str], timeout_s: float = 2.0, timeout: float | None = None) -> str:
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout_s)

    monkeypatch.setattr(tailnet_wsl_proxy, "run_windows_cli", _boom)
    assert _verify() is None


def test_non_loopback_peer_and_forged_hmac_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_wsl_proxy, "run_windows_cli", _whois_ok)
    now = int(time.time())
    assert tailnet_identity.tailnet_principal(_req(peer_ip="192.168.1.50", headers=_headers(now))) is None
    forged = dict(_headers(now), **{"X-RD-Proxy-Auth": _sign(LOGIN, REMOTE, now, "y" * 40)})
    assert tailnet_identity.tailnet_principal(_req(headers=forged)) is None


def test_stale_ts_and_multi_hop_xff_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_wsl_proxy, "run_windows_cli", _whois_ok)
    now = int(time.time())
    old = now - 31
    stale = {"Tailscale-User-Login": LOGIN, "X-RD-Proxy-Ts": str(old), "X-RD-Proxy-Auth": _sign(LOGIN, REMOTE, old)}
    assert tailnet_identity.tailnet_principal(_req(headers=stale)) is None
    multi = dict(_headers(now), **{"X-Forwarded-For": f"{REMOTE}, 10.0.0.1"})
    assert tailnet_identity.tailnet_principal(_req(headers=multi)) is None


@pytest.mark.parametrize("bad", ["", "short", "has space " + "x" * 30, "ünïcode-secret-" + "x" * 20])
def test_invalid_secret_and_bad_inputs_fail_closed(bad: str) -> None:
    assert _verify(secret=bad, sig_header="0" * 64) is None
    assert _verify(resolved_host=f"{REMOTE},10.0.0.1") is None
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=math.nan) is None
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=True) is None  # type: ignore[arg-type]


def test_no_bare_asserts_in_wsl_proxy_module() -> None:
    tree = ast.parse(Path("backend/tailnet_wsl_proxy.py").read_text(encoding="utf-8"))
    assert not any(isinstance(n, ast.Assert) for n in ast.walk(tree))
