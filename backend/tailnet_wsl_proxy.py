"""Fail-closed WSL2 + Windows ``tailscale serve`` socket corroboration (#5530).

Corroborates a loopback request via /proc/net/tcp* plus Windows tasklist/netstat before whois.
"""

from __future__ import annotations

import csv
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import struct
import subprocess
from typing import TypeGuard

_TAILNET_V4 = ipaddress.ip_network("100.64.0.0/10")
_TAILNET_V6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_DEFAULT_WINDOWS_TASKLIST_CLI = "/mnt/c/Windows/System32/tasklist.exe"
_DEFAULT_WINDOWS_NETSTAT_CLI = "/mnt/c/Windows/System32/netstat.exe"
_PROC_NET_TCP_PATHS: tuple[str, ...] = ("/proc/net/tcp", "/proc/net/tcp6")

IPAddr = ipaddress.IPv4Address | ipaddress.IPv6Address


MAX_WHOIS_BYTES = 65536
PROXY_TS_SKEW_SECONDS = 30
_DEFAULT_WINDOWS_TAILSCALE_CLI = "/mnt/c/Program Files/Tailscale/tailscale.exe"


def _is_valid_timeout(timeout: object) -> bool:
    return (
        isinstance(timeout, (int, float))
        and not isinstance(timeout, bool)
        and math.isfinite(timeout)
        and 0 < timeout <= 10
    )


def is_valid_proxy_secret(secret: object) -> TypeGuard[str]:
    """Pre: secret is str of 32..256 printable ASCII (0x21..0x7E), no whitespace/control."""
    return isinstance(secret, str) and 32 <= len(secret) <= 256 and all(0x21 <= ord(c) <= 0x7E for c in secret)


def valid_proxy_secret_from_env() -> str | None:
    """Return the configured proxy secret iff it passes strict validation, else None (fail closed)."""
    secret = os.environ.get("DASHBOARD_TAILSCALE_PROXY_SECRET", "")
    return secret if is_valid_proxy_secret(secret) else None


def normalize_ip(host: str | None) -> IPAddr | None:
    if not isinstance(host, str) or not host.strip():
        return None
    try:
        addr = ipaddress.ip_address(host.strip())
    except ValueError:
        return None
    return addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped else addr


def is_valid_port(port: object) -> TypeGuard[int]:
    return isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535


def is_tailnet_ip(addr: IPAddr) -> bool:
    return addr in _TAILNET_V4 or addr in _TAILNET_V6


def run_windows_cli(argv: list[str], *, timeout: float | None = None, timeout_s: float | None = None) -> str | None:
    """Run a Windows executable from WSL2 (shell=False), failing closed on any error."""
    effective = timeout_s if timeout_s is not None else timeout
    if effective is None or not argv or not all(isinstance(arg, str) for arg in argv):
        return None
    if not _is_valid_timeout(effective) or not os.path.isfile(argv[0]):
        return None
    try:
        proc = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=effective,
            check=False,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        return None
    if proc.returncode != 0 or not proc.stdout or not proc.stdout.strip():
        return None
    return proc.stdout if len(proc.stdout.encode("utf-8", "replace")) <= MAX_WHOIS_BYTES else None


def _whois_login_for_host(resolved_host: str) -> str | None:
    """Corroborate via ``tailscale.exe whois --json``; None on timeout/error/mismatch type."""
    cli = os.environ.get("DASHBOARD_TAILSCALE_WHOIS_CLI", _DEFAULT_WINDOWS_TAILSCALE_CLI)
    try:
        output = run_windows_cli([cli, "whois", "--json", resolved_host], timeout_s=2.0)
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
        return None
    if output is None:
        return None
    try:
        data = json.loads(output)
    except (ValueError, json.JSONDecodeError):
        return None
    profile = data.get("UserProfile") if isinstance(data, dict) else None
    login = profile.get("LoginName") if isinstance(profile, dict) else None
    return login.strip() if isinstance(login, str) and login.strip() else None


def verify_wsl_proxy_assertion(
    *,
    login: object,
    resolved_host: object,
    ts_header: object,
    sig_header: object,
    secret: object,
    now_epoch: object,
) -> str | None:
    """Verify HMAC-SHA256 Windows-relay assertion (Option A, #5530).

    Post: returns login iff secret valid, ts within +/-30s of now_epoch, HMAC
    matches via compare_digest over ``ts|login|canonical_ip``, host is a single
    canonical tailnet IP, and (when strict ``DASHBOARD_TAILSCALE_WSL_WHOIS=1``)
    whois confirms the same login; otherwise None. Never logs secret/signature.
    """
    if not is_valid_proxy_secret(secret):
        return None
    if not isinstance(login, str) or login != login.strip() or not login or len(login) > 254:
        return None
    if not all(0x21 <= ord(c) <= 0x7E for c in login):
        return None
    if not isinstance(resolved_host, str) or resolved_host != resolved_host.strip():
        return None
    if "," in resolved_host or "%" in resolved_host or any(c.isspace() for c in resolved_host):
        return None
    addr = normalize_ip(resolved_host)
    if addr is None or not is_tailnet_ip(addr):
        return None
    if resolved_host != str(addr) and resolved_host.lower() != f"::ffff:{addr}":
        return None
    if isinstance(now_epoch, bool) or not isinstance(now_epoch, int) or now_epoch <= 0:
        return None
    if not isinstance(ts_header, str) or not ts_header.isdigit() or len(ts_header) > 12:
        return None
    ts = int(ts_header)
    if abs(now_epoch - ts) > PROXY_TS_SKEW_SECONDS:
        return None
    if not isinstance(sig_header, str) or len(sig_header) != 64:
        return None
    try:
        sig_bytes = bytes.fromhex(sig_header)
    except ValueError:
        return None
    if len(sig_bytes) != 32:
        return None
    msg = f"{ts}|{login}|{addr}".encode("ascii")
    expected = hmac.new(secret.encode("ascii"), msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig_header.lower(), expected):
        return None
    if os.environ.get("DASHBOARD_TAILSCALE_WSL_WHOIS", "") == "1":
        whois_login = _whois_login_for_host(str(addr))
        if whois_login is None or whois_login.lower() != login.lower():
            return None
    return login


def _decode_proc_net_endpoint(raw: str) -> tuple[IPAddr, int] | None:
    hex_ip, sep, hex_port = raw.partition(":")
    if not sep:
        return None
    try:
        port = int(hex_port, 16)
        if len(hex_ip) == 8:
            addr: IPAddr = ipaddress.IPv4Address(struct.pack("=I", int(hex_ip, 16)))
        elif len(hex_ip) == 32:
            v6 = ipaddress.IPv6Address(struct.pack("=4I", *(int(hex_ip[i : i + 8], 16) for i in range(0, 32, 8))))
            addr = v6.ipv4_mapped if v6.ipv4_mapped is not None else v6
        else:
            return None
    except ValueError:
        return None
    return (addr, port) if is_valid_port(port) else None


def _has_linux_client_socket(target_peer: IPAddr, transport_port: int, server_port: int) -> bool | None:
    """Return True if a Linux socket owns the client side, False if none, None if unreadable."""
    readable_any = False
    for path in _PROC_NET_TCP_PATHS:
        try:
            with open(path, encoding="utf-8") as proc_file:
                lines = proc_file.readlines()
        except OSError:
            continue
        readable_any = True
        for line in lines[1:]:
            parts = line.split()
            if len(parts) < 8 or parts[3] == "0A":
                continue
            local, remote = _decode_proc_net_endpoint(parts[1]), _decode_proc_net_endpoint(parts[2])
            if local == (target_peer, transport_port) and remote and remote[0].is_loopback and remote[1] == server_port:
                return True
    return False if readable_any else None


def _windows_tailscaled_service_pids(*, timeout: float) -> frozenset[int]:
    cli = os.environ.get("DASHBOARD_WINDOWS_TASKLIST_CLI", _DEFAULT_WINDOWS_TASKLIST_CLI)
    output = run_windows_cli([cli, "/FI", "IMAGENAME eq tailscaled.exe", "/FO", "CSV", "/NH"], timeout=timeout)
    if output is None:
        return frozenset()
    pids = {
        int(row[1].strip())
        for row in csv.reader(io.StringIO(output))
        if len(row) >= 4
        and row[0].strip().lower() == "tailscaled.exe"
        and row[3].strip() == "0"
        and row[1].strip().isdigit()
        and int(row[1].strip()) > 0
    }
    return frozenset(pids)


def _parse_windows_endpoint(raw: str) -> tuple[IPAddr, int] | None:
    if raw.startswith("["):
        host_part, sep, port_part = raw[1:].partition("]:")
        host_part = host_part.split("%", 1)[0]
    else:
        host_part, sep, port_part = raw.rpartition(":")
    addr = normalize_ip(host_part) if sep else None
    if addr is None or not port_part.isdigit():
        return None
    port = int(port_part)
    return (addr, port) if 0 <= port <= 65535 else None


def _windows_tailscaled_active_peer_port(
    *,
    tailscaled_pids: frozenset[int],
    client: tuple[IPAddr, int],
    server_port: int,
    target_peer: IPAddr,
    timeout: float,
) -> int | None:
    output = run_windows_cli(
        [os.environ.get("DASHBOARD_WINDOWS_NETSTAT_CLI", _DEFAULT_WINDOWS_NETSTAT_CLI), "-ano"], timeout=timeout
    )
    if output is None:
        return None
    listening: dict[int, set[tuple[IPAddr, int]]] = {}
    has_backend: set[int] = set()
    inbound_peers: dict[int, list[tuple[IPAddr, int, int]]] = {}
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP" or not parts[4].isdigit():
            continue
        pid = int(parts[4])
        local = _parse_windows_endpoint(parts[1]) if pid in tailscaled_pids else None
        remote = _parse_windows_endpoint(parts[2]) if local is not None else None
        if local is None or remote is None:
            continue
        state = parts[3].upper()
        if state == "LISTENING":
            listening.setdefault(pid, set()).add(local)
        elif state == "ESTABLISHED":
            if (
                local == client
                and remote[0].is_loopback
                and remote[0].version == client[0].version
                and remote[1] == server_port
            ):
                has_backend.add(pid)
            if is_tailnet_ip(local[0]) and remote[0] == target_peer and is_valid_port(remote[1]):
                inbound_peers.setdefault(pid, []).append((local[0], local[1], remote[1]))
    for pid in has_backend:
        listeners = listening.get(pid, set())
        for local_ip, local_port, remote_port in inbound_peers.get(pid, ()):
            if any(
                lp == local_port and (lip == local_ip or (lip.is_unspecified and lip.version == local_ip.version))
                for lip, lp in listeners
            ):
                return remote_port
    return None


def verify_wsl_serve_peer_port(
    *,
    transport_peer: str | None,
    transport_port: int | None,
    server_port: int | None,
    resolved_host: str | None,
    timeout: float,
) -> int | None:
    """Verify a WSL2 loopback request came from Windows ``tailscale serve`` proxying ``resolved_host``.

    Pre: loopback ``transport_peer``, valid ``transport_port != server_port``, tailnet ``resolved_host``.
    Post: returns corroborated inbound peer port (``1..65535``) bound to this exact request, or ``None``.
    """
    if not _is_valid_timeout(timeout):
        return None
    peer_ip, target_ip = normalize_ip(transport_peer), normalize_ip(resolved_host)
    if not (
        peer_ip is not None
        and peer_ip.is_loopback
        and is_valid_port(transport_port)
        and is_valid_port(server_port)
        and transport_port != server_port
        and target_ip is not None
        and is_tailnet_ip(target_ip)
    ):
        return None
    if _has_linux_client_socket(peer_ip, transport_port, server_port) is not False:
        return None
    pids = _windows_tailscaled_service_pids(timeout=timeout)
    if not pids:
        return None
    return _windows_tailscaled_active_peer_port(
        tailscaled_pids=pids,
        client=(peer_ip, transport_port),
        server_port=server_port,
        target_peer=target_ip,
        timeout=timeout,
    )
