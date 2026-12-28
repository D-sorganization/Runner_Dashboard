"""Fail-closed WSL2 + Windows ``tailscale serve`` socket corroboration (#5530).

Corroborates a WSL2 loopback request before querying ``tailscale.exe whois``:
1. WSL2 ``/proc/net/tcp*`` verifies UID 0 (``/init`` relay), rejecting local
   unprivileged WSL2 processes; missing Linux client sockets (mirrored mode)
   require an exact client-port match in step 3.
2. Windows ``tasklist.exe`` resolves Session-0 (Services) ``tailscaled.exe`` PIDs.
3. Windows ``netstat.exe -ano`` confirms one of those PIDs simultaneously holds
   an ESTABLISHED loopback socket to ``server_port`` and an ESTABLISHED inbound
   tailnet socket from ``resolved_host`` to one of its own LISTENING ports.
"""

from __future__ import annotations

import csv
import io
import ipaddress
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


def normalize_ip(host: str | None) -> IPAddr | None:
    if not host:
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


def run_windows_cli(argv: list[str], *, timeout: float) -> str | None:
    """Run a Windows executable from WSL2, failing closed (``None``) on any error."""
    if not argv or not os.path.isfile(argv[0]):
        return None
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout if proc.returncode == 0 and proc.stdout.strip() else None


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


def _wsl_loopback_client_origin(target_peer: IPAddr, transport_port: int, server_port: int) -> str:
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
            if len(parts) < 8 or parts[3] != "01":
                continue
            local, remote = _decode_proc_net_endpoint(parts[1]), _decode_proc_net_endpoint(parts[2])
            if (
                local == (target_peer, transport_port)
                and remote is not None
                and remote[0].is_loopback
                and remote[1] == server_port
            ):
                return "wsl_relay" if parts[7] == "0" else "unprivileged_local"
    return "no_linux_client_socket" if readable_any else "unreadable"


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
    server_port: int,
    target_peer: IPAddr,
    require_exact_client_port: int | None,
    timeout: float,
) -> int | None:
    cli = os.environ.get("DASHBOARD_WINDOWS_NETSTAT_CLI", _DEFAULT_WINDOWS_NETSTAT_CLI)
    output = run_windows_cli([cli, "-ano"], timeout=timeout)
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
                local[0].is_loopback
                and remote == (remote[0], server_port)
                and remote[0].is_loopback
                and (require_exact_client_port is None or local[1] == require_exact_client_port)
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

    Pre: loopback ``transport_peer``, valid ``transport_port`` and ``server_port``, tailnet ``resolved_host``.
    Post: returns corroborated inbound peer port (``1..65535``) or ``None`` (fail closed).
    """
    peer_ip, target_ip = normalize_ip(transport_peer), normalize_ip(resolved_host)
    if not (
        peer_ip is not None
        and peer_ip.is_loopback
        and is_valid_port(transport_port)
        and is_valid_port(server_port)
        and target_ip is not None
        and is_tailnet_ip(target_ip)
    ):
        return None
    origin = _wsl_loopback_client_origin(peer_ip, transport_port, server_port)
    if origin in ("unprivileged_local", "unreadable"):
        return None
    pids = _windows_tailscaled_service_pids(timeout=timeout)
    if not pids:
        return None
    return _windows_tailscaled_active_peer_port(
        tailscaled_pids=pids,
        server_port=server_port,
        target_peer=target_ip,
        require_exact_client_port=transport_port if origin == "no_linux_client_socket" else None,
        timeout=timeout,
    )
