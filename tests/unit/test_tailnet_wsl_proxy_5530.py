"""Failing-first tests for HMAC Windows-relay assertion (#5530, Option A)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import importlib.util
import math
import socket
import subprocess
import threading
import time
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import tailnet_identity
import tailnet_wsl_proxy
from starlette.requests import HTTPConnection, Request
from tailnet_identity import WhoIsIdentity

SECRET = "x" * 48
LOGIN = "user@example.com"
REMOTE = "100.64.0.20"
ROOT = Path(__file__).resolve().parents[2]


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


def _whois_ok(argv: list[str], *, timeout: float) -> str:
    return '{"UserProfile":{"LoginName":"user@example.com"}}'


def test_spoofed_loopback_headers_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    assert tailnet_identity.tailnet_principal(_req(headers={"Tailscale-User-Login": LOGIN})) is None


def test_valid_assertion_keeps_operator_write_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_OPERATOR_WRITES", "1")
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    result = tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time()))))
    assert result is not None and result.id == f"tailscale:{LOGIN}"
    assert {"operator", "admin"} <= set(result.roles)


@pytest.mark.parametrize(
    "whois", [None, '{"UserProfile":{"LoginName":"evil@example.com"}}', "x" * 70_000], ids=["timeout", "forged", "big"]
)
def test_bad_whois_fails_closed(monkeypatch: pytest.MonkeyPatch, whois: str | None) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", lambda argv, timeout: whois)
    assert tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time())))) is None


@pytest.mark.parametrize(
    "key,value", [("DASHBOARD_TAILSCALE_WSL_WHOIS", "0"), ("DASHBOARD_TAILSCALE_PROXY_SECRET", "x")]
)
def test_whois_is_mandatory_and_bad_secret_denies(monkeypatch: pytest.MonkeyPatch, key: str, value: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv(key, value)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda h, p: WhoIsIdentity(LOGIN, "n"))
    assert tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time())))) is None


def test_mtls_bridge_result_wins_over_relay_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    request = _req(headers={"Tailscale-User-Login": LOGIN})
    request.scope["rd.serve_whois"] = WhoIsIdentity(LOGIN, "n")
    assert tailnet_identity.tailnet_principal(request) is not None


def test_large_netstat_output_is_not_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    done = subprocess.CompletedProcess([], 0, stdout="x" * 200_000)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: done)
    assert tailnet_wsl_proxy.run_windows_cli([__file__], timeout=1.0) == done.stdout


def _relay() -> ModuleType:
    spec = importlib.util.spec_from_file_location("relay_5530", ROOT / "scripts/windows/tailscale_wsl_proxy.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _serve_request(*extra: str) -> bytes:
    lines = ["GET /api/status HTTP/1.1", f"Tailscale-User-Login: {LOGIN}", "X-RD-Proxy-Auth: forged", *extra]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def test_relay_reads_session_number_column(monkeypatch: pytest.MonkeyPatch) -> None:
    relay = _relay()
    row = '"tailscaled.exe","4321","Services","0","40,000 K"'
    net = "  TCP    127.0.0.1:5000    127.0.0.1:8322    ESTABLISHED    4321"
    monkeypatch.setattr(relay, "_run", lambda argv: row if argv[0] == "tasklist.exe" else net)
    assert relay._peer_owned(5000) and not relay._peer_owned(5001)


def test_relay_output_is_admitted_through_proxy_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    raw = _serve_request(f"X-Forwarded-For: {REMOTE}", "Connection: keep-alive")
    sent = _relay().build_upstream_request(raw + b"GET /smuggled", SECRET, int(time.time()))
    assert b"Connection: close\r\n" in sent
    assert b"smuggled" not in sent and b"keep-alive" not in sent and b"forged" not in sent
    pairs = [line.split(": ", 1) for line in sent.decode().split("\r\n")[1:] if line]
    scope = {"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in pairs]}
    scope.update(client=("127.0.0.1", 54321), server=("127.0.0.1", 8321), scheme="http")
    seen: list[object] = []

    async def app(inner: Any, receive: Any, send: Any) -> None:
        seen.append(tailnet_identity.tailnet_principal(HTTPConnection(inner)))

    asyncio.run(tailnet_identity.build_asgi_app(app)(scope, None, None))
    assert seen[0] is not None


@pytest.mark.parametrize(
    "extra",
    [
        (),
        (f"X-Forwarded-For: {REMOTE}, 10.0.0.1",),
        ("X-Forwarded-For: 8.8.8.8",),
        (f"X-Forwarded-For: {REMOTE}", f"x-forwarded-for: {REMOTE}"),
        (f"X-Forwarded-For: {REMOTE}", "Transfer-Encoding: chunked"),
        (f"X-Forwarded-For: {REMOTE}", "Content-Length: 5"),
    ],
)
def test_relay_rejects_unsafe_requests(extra: tuple[str, ...]) -> None:
    with pytest.raises(ValueError):
        _relay().build_upstream_request(_serve_request(*extra), SECRET, int(time.time()))


def test_relay_streams_response_before_backend_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    relay, received = _relay(), threading.Event()
    with socket.create_server(("127.0.0.1", 0)) as server:

        def backend() -> None:
            conn = server.accept()[0]
            with conn:
                conn.recv(100)
                conn.sendall(b"first")
                conn.sendall(b"second" if received.wait(5) else b"buffered")

        thread = threading.Thread(target=backend)
        thread.start()
        monkeypatch.setattr(relay, "BACKEND", server.getsockname())
        chunks: list[bytes] = []
        client = SimpleNamespace(sendall=lambda data: (chunks.append(data), received.set()))
        relay._forward(b"GET", client)
        thread.join(5)
    assert b"".join(chunks) == b"firstsecond"


def test_non_loopback_peer_and_forged_hmac_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    now = int(time.time())
    assert tailnet_identity.tailnet_principal(_req(peer_ip="192.168.1.50", headers=_headers(now))) is None
    forged = dict(_headers(now), **{"X-RD-Proxy-Auth": _sign(LOGIN, REMOTE, now, "y" * 40)})
    assert tailnet_identity.tailnet_principal(_req(headers=forged)) is None


def test_stale_ts_and_multi_hop_xff_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    now = int(time.time())
    old = now - 31
    stale = {"Tailscale-User-Login": LOGIN, "X-RD-Proxy-Ts": str(old), "X-RD-Proxy-Auth": _sign(LOGIN, REMOTE, old)}
    assert tailnet_identity.tailnet_principal(_req(headers=stale)) is None
    multi = dict(_headers(now), **{"X-Forwarded-For": f"{REMOTE}, 10.0.0.1"})
    assert tailnet_identity.tailnet_principal(_req(headers=multi)) is None


@pytest.mark.parametrize("bad", ["", "short", "has space " + "x" * 30, "ünïcode-secret-" + "x" * 20])
def test_invalid_secret_and_bad_inputs_fail_closed(bad: str) -> None:
    now = int(time.time())
    kw: dict[str, Any] = {"login": LOGIN, "resolved_host": REMOTE, "ts_header": str(now), "now_epoch": now}
    kw.update(sig_header=_sign(LOGIN, REMOTE, now), secret=SECRET)
    verify = tailnet_wsl_proxy.verify_wsl_proxy_assertion
    assert verify(**kw) == LOGIN
    for over in ({"secret": bad}, {"resolved_host": f"{REMOTE},10.0.0.1"}, {"sig_header": "\u00e9" * 64}):
        assert verify(**{**kw, **over}) is None
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=math.nan) is None
    assert tailnet_wsl_proxy.run_windows_cli(["/bin/true"], timeout=True) is None


# ---------------------------------------------------------------------------
# #5530: strict fail-closed env parsing and canonical IP validation before
# spawning the Windows whois CLI (spec threat-matrix rows 4 and 5).
# ---------------------------------------------------------------------------

_NON_CANONICAL_TRUE = ["true", "True", "TRUE", "yes", "Yes", "on", " 1", "1 ", " 1 ", "2", "enabled"]


@pytest.mark.parametrize("value", _NON_CANONICAL_TRUE)
def test_non_canonical_env_flag_values_disable_tailnet_auth(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_AUTH", value)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    assert tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time())))) is None


def test_unrecognized_env_flag_warns_once_without_echoing_value(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    probe = "not-a-bool-probe-value"
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_AUTH", probe)
    with caplog.at_level("WARNING", logger="dashboard"):
        assert not tailnet_identity._tailscale_auth_enabled()
        assert not tailnet_identity._tailscale_auth_enabled()
    warnings = [record.getMessage() for record in caplog.records if "DASHBOARD_TAILSCALE_AUTH" in record.getMessage()]
    assert len(warnings) == 1
    assert probe not in warnings[0]


@pytest.mark.parametrize("value", _NON_CANONICAL_TRUE)
def test_non_canonical_env_flag_values_disable_wsl_whois(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_WSL_WHOIS", value)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    assert tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time())))) is None


@pytest.mark.parametrize("value", ["yes", "true", " 1 "])
def test_non_canonical_direct_allow_never_admits_tailnet_peer(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_DIRECT_ALLOW", value)
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: WhoIsIdentity(LOGIN, "n"))
    assert tailnet_identity.tailnet_principal(_req(peer_ip=REMOTE, headers={})) is None


@pytest.mark.parametrize("value", _NON_CANONICAL_TRUE)
def test_non_canonical_operator_writes_never_grant_operator_roles(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_OPERATOR_WRITES", value)
    monkeypatch.setenv("DASHBOARD_LOOPBACK_OPERATOR_WRITES", value)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    admitted = tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time()))))
    assert admitted is not None
    assert not {"operator", "admin"} & set(admitted.roles)


def test_canonical_one_still_enables_direct_allow_and_operator_roles(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_DIRECT_ALLOW", "1")
    monkeypatch.setenv("DASHBOARD_TAILSCALE_OPERATOR_WRITES", "1")
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: WhoIsIdentity(LOGIN, "n"))
    admitted = tailnet_identity.tailnet_principal(_req(peer_ip=REMOTE, headers={}))
    assert admitted is not None
    assert {"operator", "admin", "tailnet-approver"} <= set(admitted.roles)


@pytest.mark.parametrize(
    "self_ips",
    [
        "100.64.0.10,not-an-ip",
        "100.64.0.10,100.64.0.10%eth0",
        "100.64.0.10,",
        ",100.64.0.10",
        "100.64.0.10,100.64.0.256",
        "not-an-ip",
    ],
)
def test_malformed_self_ips_fails_closed_for_approver_role(monkeypatch: pytest.MonkeyPatch, self_ips: str) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_SELF_IPS", self_ips)
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    admitted = tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time()))))
    assert admitted is not None
    assert admitted.roles == ["loopback"]


def test_padded_valid_self_ips_tokens_still_grant_approver_role(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    monkeypatch.setenv("DASHBOARD_TAILSCALE_SELF_IPS", " 100.64.0.10 , fd7a:115c:a1e0::1 ")
    monkeypatch.setattr(tailnet_identity, "run_windows_cli", _whois_ok)
    admitted = tailnet_identity.tailnet_principal(_req(headers=_headers(int(time.time()))))
    assert admitted is not None
    assert "tailnet-approver" in admitted.roles


@pytest.mark.parametrize(
    "host",
    [
        "100.64.0.20 & calc",
        "100.64.0.20,10.0.0.1",
        "100.64.0.20%eth0",
        " 100.64.0.20",
        "100.64.0.20 ",
        "tail.example.com",
        "",
        "100.64.0.256",
    ],
)
def test_non_ip_whois_host_never_spawns_windows_cli(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    _env(monkeypatch)
    spawned: list[list[str]] = []

    def record(argv: list[str], *, timeout: float) -> str:
        spawned.append(argv)
        return _whois_ok(argv, timeout=timeout)

    monkeypatch.setattr(tailnet_identity, "run_windows_cli", record)
    assert tailnet_identity._tailscaled_whois_windows_cli(host, 443) is None
    assert tailnet_identity._tailscaled_whois(host, 443) is None
    assert spawned == []


def test_windows_whois_cli_receives_canonical_host_and_port(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    seen: list[list[str]] = []

    def fake(argv: list[str], *, timeout: float) -> str:
        seen.append(argv)
        return _whois_ok(argv, timeout=timeout)

    monkeypatch.setattr(tailnet_identity, "run_windows_cli", fake)
    assert tailnet_identity._tailscaled_whois_windows_cli("fd7a:115c:a1e0:0::1", 443) is not None
    assert seen[-1][0].endswith("tailscale.exe")
    assert seen[-1][1:3] == ["whois", "--json"]
    assert seen[-1][3] == "[fd7a:115c:a1e0::1]:443"
    assert tailnet_identity._tailscaled_whois_windows_cli("100.64.0.20", 443) is not None
    assert seen[-1][3] == "100.64.0.20:443"
