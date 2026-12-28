"""WSL2 Windows-hosted tailscale whois bridge (#4577, #5530)."""

from __future__ import annotations

import json
import struct
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
import tailnet_identity
import tailnet_wsl_proxy


def _payload(login: str, display: str = "") -> str:
    profile: dict[str, str] = {"LoginName": login}
    if display:
        profile["DisplayName"] = display
    return json.dumps({"UserProfile": profile})


_EMPTY_PROC_TCP = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
_APPROVER_LOGIN = "approver@example.com"


def _proc_net_tcp_row(*, local_port: int = 54321, remote_port: int = 8321, uid: int = 0) -> str:
    ip = f"{struct.unpack('=I', bytes([127, 0, 0, 1]))[0]:08X}"
    return f"{_EMPTY_PROC_TCP} 0: {ip}:{local_port:04X} {ip}:{remote_port:04X} 01 00:00 00:00 00 {uid:5d} 0 12345 1 0\n"


def _mock_serve_request(
    *,
    transport_peer: str = "127.0.0.1",
    transport_port: int = 58310,
    server: tuple[str, int] | None = ("127.0.0.1", 8321),
    resolved_host: str = "100.93.80.7",
    login: str = _APPROVER_LOGIN,
) -> MagicMock:
    scope: dict[str, object] = {"rd.transport_peer": transport_peer, "rd.transport_peer_port": transport_port}
    if server is not None:
        scope["server"] = server
    headers = {"Tailscale-User-Login": login, "Tailscale-User-Name": "Approver"}
    req = MagicMock(scope=scope, client=MagicMock(host=resolved_host))
    req.headers.get.side_effect = lambda name, default=None: headers.get(name, default)
    return req


_TASKLIST_SERVICES_OUTPUT = (
    '"tailscaled.exe","6400","Services","0","48,092 K"\n"tailscaled.exe","7732","Services","0","71,516 K"\n'
)
_NETSTAT_ACTIVE_SERVE_OUTPUT = (
    "  TCP 100.122.254.109:443 0.0.0.0:0 LISTENING 7732\n"
    "  TCP [fd7a:115c:a1e0::3c01:feb9]:443 [::]:0 LISTENING 7732\n"
    "  TCP 100.122.254.109:443 100.93.80.7:51842 ESTABLISHED 7732\n"
    "  TCP 127.0.0.1:58310 127.0.0.1:8321 ESTABLISHED 7732\n"
)


def _setup_wsl_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc_tcp_content: str = _EMPTY_PROC_TCP) -> None:
    proc_tcp, proc_tcp6 = tmp_path / "tcp", tmp_path / "tcp6"
    proc_tcp.write_text(proc_tcp_content, encoding="utf-8")
    proc_tcp6.write_text("  sl local rem st\n", encoding="utf-8")
    for k, v in {
        "WSL_DISTRO_NAME": "Ubuntu-22.04",
        "DASHBOARD_TAILSCALE_AUTH": "1",
        "DASHBOARD_TAILSCALE_WSL_WHOIS": "1",
        "DASHBOARD_TAILSCALE_LOGINS": _APPROVER_LOGIN,
        "DASHBOARD_TAILSCALE_SELF_IPS": "100.122.254.109,fd7a:115c:a1e0::3c01:feb9",
        "DASHBOARD_TAILSCALE_OPERATOR_WRITES": "1",
    }.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: None)
    monkeypatch.setattr(tailnet_wsl_proxy, "_PROC_NET_TCP_PATHS", (str(proc_tcp), str(proc_tcp6)))
    monkeypatch.setattr(tailnet_identity.os.path, "isfile", lambda path: True)


def test_wsl_whois_disabled_without_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-22.04")
    monkeypatch.delenv("DASHBOARD_TAILSCALE_WSL_WHOIS", raising=False)
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: None)
    run = Mock()
    monkeypatch.setattr(tailnet_identity.subprocess, "run", run)
    assert tailnet_identity._tailscaled_whois("127.0.0.1", 8321) is None
    run.assert_not_called()


def test_wsl_whois_missing_cli_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-22.04")
    monkeypatch.setenv("DASHBOARD_TAILSCALE_WSL_WHOIS", "1")
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: None)
    monkeypatch.setattr(tailnet_identity.os.path, "isfile", lambda path: False)
    assert tailnet_identity._tailscaled_whois("127.0.0.1", 8321) is None


def test_wsl_whois_parses_matching_windows_cli_output(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-22.04")
    monkeypatch.setenv("DASHBOARD_TAILSCALE_WSL_WHOIS", "1")
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: None)
    monkeypatch.setattr(tailnet_identity.os.path, "isfile", lambda path: True)

    completed = Mock(returncode=0, stdout=_payload("operator@github.com", "Operator"))
    run = Mock(return_value=completed)
    monkeypatch.setattr(tailnet_identity.subprocess, "run", run)

    result = tailnet_identity._tailscaled_whois("127.0.0.1", 54321)
    assert result == tailnet_identity.WhoIsIdentity(login="operator@github.com", name="Operator")
    argv = run.call_args.args[0]
    assert "--json" in argv


def test_wsl_whois_malformed_payload_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu-22.04")
    monkeypatch.setenv("DASHBOARD_TAILSCALE_WSL_WHOIS", "1")
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: None)
    monkeypatch.setattr(tailnet_identity.os.path, "isfile", lambda path: True)

    completed = Mock(returncode=0, stdout='{"UserProfile": {}}')
    monkeypatch.setattr(tailnet_identity.subprocess, "run", Mock(return_value=completed))
    assert tailnet_identity._tailscaled_whois("127.0.0.1", 54321) is None


def test_localapi_success_skips_windows_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    identity = tailnet_identity.WhoIsIdentity(login="owner@example.com", name="Owner")
    monkeypatch.setattr(tailnet_identity, "_tailscaled_whois_localapi", lambda host, port: identity)
    run = Mock()
    monkeypatch.setattr(tailnet_identity.subprocess, "run", run)
    assert tailnet_identity._tailscaled_whois("127.0.0.1", 8321) is identity
    run.assert_not_called()


def _install_fake_windows_tools(
    monkeypatch: pytest.MonkeyPatch,
    *,
    tasklist: str = _TASKLIST_SERVICES_OUTPUT,
    netstat: str = _NETSTAT_ACTIVE_SERVE_OUTPUT,
    whois: dict[str, str] | None = None,
    forbid_tailscale: bool = False,
) -> list[list[str]]:
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: object) -> Mock:
        calls.append(argv)
        exe = argv[0].lower()
        if exe.endswith("tasklist.exe"):
            return Mock(returncode=0, stdout=tasklist, stderr="")
        if exe.endswith("netstat.exe"):
            return Mock(returncode=0, stdout=netstat, stderr="")
        if exe.endswith("tailscale.exe"):
            assert not forbid_tailscale, f"tailscale.exe must not be queried: {argv}"
            if whois and argv[-1] in whois:
                return Mock(returncode=0, stdout=whois[argv[-1]], stderr="")
            return Mock(returncode=1, stdout="", stderr="peer not found")
        raise AssertionError(f"unexpected subprocess argv: {argv}")

    monkeypatch.setattr(tailnet_identity.subprocess, "run", _fake_run)
    return calls


def test_wsl_serve_loopback_proxy_admits_verified_tailnet_peer(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Windows tailscale serve (mirrored exact client port) admits verified CGNAT peer (#5530)."""
    _setup_wsl_env(monkeypatch, tmp_path)
    calls = _install_fake_windows_tools(monkeypatch, whois={"100.93.80.7:51842": _payload(_APPROVER_LOGIN, "Approver")})
    assert tailnet_identity.tailnet_principal(_mock_serve_request(transport_peer="::1", transport_port=58310)) is None
    principal = tailnet_identity.tailnet_principal(_mock_serve_request(transport_port=58310))
    assert principal is not None
    assert principal.id == f"tailscale:{_APPROVER_LOGIN}"
    assert {"loopback", tailnet_identity.TAILNET_APPROVER_ROLE, "operator", "admin"} <= set(principal.roles)
    assert not any(c[0].lower().endswith("tailscale.exe") and c[-1].startswith("127.0.0.1:") for c in calls)


def test_wsl_serve_ipv6_tailnet_peer_brackets_whois_addr(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """IPv6 tailnet peer passes RFC 3986 bracketed [ipv6]:port to tailscale.exe whois (#5530)."""
    _setup_wsl_env(monkeypatch, tmp_path)
    netstat_v6 = (
        "  TCP [fd7a:115c:a1e0::3c01:feb9]:443 [::]:0 LISTENING 7732\n"
        "  TCP [fd7a:115c:a1e0::3c01:feb9]:443 [fd7a:115c:a1e0::99]:60123 ESTABLISHED 7732\n"
        "  TCP 127.0.0.1:58310 127.0.0.1:8321 ESTABLISHED 7732\n"
    )
    _install_fake_windows_tools(
        monkeypatch, netstat=netstat_v6, whois={"[fd7a:115c:a1e0::99]:60123": _payload(_APPROVER_LOGIN)}
    )
    principal = tailnet_identity.tailnet_principal(_mock_serve_request(resolved_host="fd7a:115c:a1e0::99"))
    assert principal is not None
    assert principal.id == f"tailscale:{_APPROVER_LOGIN}"
    assert tailnet_identity.TAILNET_APPROVER_ROLE in principal.roles


@pytest.mark.parametrize("uid", [0, 1000], ids=["uid0_nat_relay_or_root", "unprivileged_uid1000"])
def test_wsl_serve_linux_client_socket_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, uid: int) -> None:
    """Any Linux-owned client socket (unprivileged, root, or NAT /init relay) fails closed before Windows calls."""
    _setup_wsl_env(monkeypatch, tmp_path, _proc_net_tcp_row(local_port=58310, remote_port=8321, uid=uid))
    run = Mock(side_effect=AssertionError("must reject Linux client socket before spawning Windows tools"))
    monkeypatch.setattr(tailnet_identity.subprocess, "run", run)
    assert tailnet_identity.tailnet_principal(_mock_serve_request(transport_port=58310)) is None
    run.assert_not_called()


@pytest.mark.parametrize(
    ("tasklist", "netstat"),
    [
        pytest.param(
            _TASKLIST_SERVICES_OUTPUT,
            "  TCP 100.122.254.109:443 0.0.0.0:0 LISTENING 7732\n"
            "  TCP 100.122.254.109:443 100.93.80.7:51842 ESTABLISHED 7732\n"
            "  TCP 127.0.0.1:58310 127.0.0.1:8321 ESTABLISHED 9999\n",
            id="no_tailscaled_backend",
        ),
        pytest.param(
            _TASKLIST_SERVICES_OUTPUT,
            "  TCP 100.122.254.109:443 0.0.0.0:0 LISTENING 7732\n"
            "  TCP 100.122.254.109:443 100.125.64.108:51842 ESTABLISHED 7732\n"
            "  TCP 127.0.0.1:58310 127.0.0.1:8321 ESTABLISHED 7732\n",
            id="no_matching_inbound_peer",
        ),
        pytest.param('"tailscaled.exe","7732","Console","1","12,000 K"\n', _NETSTAT_ACTIVE_SERVE_OUTPUT, id="non_svc"),
    ],
)
def test_wsl_serve_forged_loopback_without_verified_tailscaled_proxy_fails_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, tasklist: str, netstat: str
) -> None:
    """Forged loopback fails closed without active Session-0 tailscaled exact backend + inbound peer (#5530)."""
    _setup_wsl_env(monkeypatch, tmp_path)
    _install_fake_windows_tools(monkeypatch, tasklist=tasklist, netstat=netstat, forbid_tailscale=True)
    assert tailnet_identity.tailnet_principal(_mock_serve_request(transport_port=58310)) is None


def test_wsl_serve_mismatched_whois_login_and_missing_proc_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Mismatched whois login, missing scope['server'], and unreadable /proc/net/tcp* fail closed (#5530)."""
    _setup_wsl_env(monkeypatch, tmp_path)
    _install_fake_windows_tools(monkeypatch, whois={"100.93.80.7:51842": _payload("other@example.com")})
    assert tailnet_identity.tailnet_principal(_mock_serve_request(transport_port=58310)) is None

    run = Mock(side_effect=AssertionError("must fail closed before spawning Windows tools"))
    monkeypatch.setattr(tailnet_identity.subprocess, "run", run)
    assert tailnet_identity.tailnet_principal(_mock_serve_request(server=None)) is None
    monkeypatch.setattr(tailnet_wsl_proxy, "_PROC_NET_TCP_PATHS", (str(tmp_path / "missing"),))
    assert tailnet_identity.tailnet_principal(_mock_serve_request()) is None
    run.assert_not_called()


@pytest.mark.parametrize(
    ("forged_port", "via_nat_relay"),
    [(41111, True), (42222, True), (60000, True), (41111, False), (42222, False)],
)
def test_wsl_serve_rejects_unrelated_local_client_ports_while_approver_session_active(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, forged_port: int, via_nat_relay: bool
) -> None:
    """Verified approver sockets exist on port 60000; unrelated local ports or NAT relays are rejected (#5530)."""
    netstat_approver = (
        "  TCP 100.122.254.109:443 0.0.0.0:0 LISTENING 7732\n"
        "  TCP 100.122.254.109:443 100.93.80.7:51000 ESTABLISHED 7732\n"
        "  TCP 127.0.0.1:60000 127.0.0.1:8321 ESTABLISHED 7732\n"
    )
    proc = _proc_net_tcp_row(local_port=forged_port, remote_port=8321, uid=0) if via_nat_relay else _EMPTY_PROC_TCP
    _setup_wsl_env(monkeypatch, tmp_path, proc)
    _install_fake_windows_tools(monkeypatch, netstat=netstat_approver, forbid_tailscale=True)
    peer = tailnet_wsl_proxy.verify_wsl_serve_peer_port(
        transport_peer="127.0.0.1",
        transport_port=forged_port,
        server_port=8321,
        resolved_host="100.93.80.7",
        timeout=2.0,
    )
    assert peer is None
    assert tailnet_identity.tailnet_principal(_mock_serve_request(transport_port=forged_port)) is None
