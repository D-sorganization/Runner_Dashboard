"""Windows relay: tailscale serve -> WSL2 dashboard (#5530 Option A).

Verifies the peer socket is owned by tailscaled.exe (Session 0), replaces client
X-RD-Proxy-* headers with an HMAC assertion, forwards one request per connection
to 127.0.0.1:8321. Fails closed. The backend also needs the same secret and
DASHBOARD_TAILSCALE_WSL_WHOIS=1. WebSocket upgrades are not relayed. The mTLS
Serve bridge (#5621) is a separate listener and does not use this assertion.
"""

from __future__ import annotations

import contextlib
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))
from tailnet_wsl_proxy import (  # noqa: E402
    is_tailnet_ip,
    is_valid_proxy_secret,
    normalize_ip,
    parse_tailscaled_service_pids,
    sign_proxy_assertion,
)

BACKEND, LISTEN = ("127.0.0.1", 8321), ("127.0.0.1", 8322)


def _run(argv: list[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5, shell=False)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _peer_owned(peer_port: int) -> bool:
    tasks = _run(["tasklist.exe", "/FI", "IMAGENAME eq tailscaled.exe", "/FO", "CSV", "/NH"])
    pids = parse_tailscaled_service_pids(tasks)
    return bool(pids) and any(
        len(p) >= 5
        and p[0].upper() == "TCP"
        and p[1] == f"127.0.0.1:{peer_port}"
        and p[2] == f"127.0.0.1:{LISTEN[1]}"
        and p[3].upper() == "ESTABLISHED"
        and p[4].isdigit()
        and int(p[4]) in pids
        for p in (ln.split() for ln in _run(["netstat.exe", "-ano"]).splitlines())
    )


def build_upstream_request(raw: bytes, secret: str, now: int) -> bytes:
    """Rewrite one request; ``ValueError`` if unsafe (no tailnet XFF would read as local loopback)."""
    head, separator, body = raw.partition(b"\r\n\r\n")
    first, *lines = head.decode("iso-8859-1").split("\r\n")
    headers: dict[str, list[str]] = {}
    kept = [first]
    for line in lines:
        name, colon, value = line.partition(":")
        if not colon or not name or name != name.strip() or "\r" in line or "\n" in line:
            raise ValueError("malformed header")
        key = name.lower()
        headers.setdefault(key, []).append(value.strip())
        if not key.startswith("x-rd-proxy-") and key not in ("connection", "keep-alive"):
            kept.append(line)
    remote, logins = headers.get("x-forwarded-for", []), headers.get("tailscale-user-login", [])
    addr = normalize_ip(remote[0]) if len(remote) == 1 else None
    if addr is None or not is_tailnet_ip(addr) or remote[0] != str(addr) or len(logins) > 1:
        raise ValueError("untrusted client identity headers")
    lengths = headers.get("content-length", ["0"])
    if not separator or "transfer-encoding" in headers or len(lengths) != 1 or not lengths[0].isdigit():
        raise ValueError("unsupported request framing")
    length = int(lengths[0])
    if len(body) < length:
        raise ValueError("incomplete or oversized body")
    if logins:
        signature = sign_proxy_assertion(now, logins[0], str(addr), secret)
        kept += [f"X-RD-Proxy-Ts: {now}", f"X-RD-Proxy-Auth: {signature}"]
    return "\r\n".join([*kept, "Connection: close", "", ""]).encode("iso-8859-1") + body[:length]


def _forward(request: bytes, client: socket.socket) -> None:
    """Stream the backend response as it arrives (SSE must not be buffered)."""
    sent = False
    try:
        with socket.create_connection(BACKEND, timeout=10) as up:
            up.settimeout(300)
            up.sendall(request)
            while chunk := up.recv(65536):
                sent = True
                client.sendall(chunk)
    except OSError:
        if not sent:
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")


def _read_request(client: socket.socket) -> bytes:
    raw, length = b"", None
    while length is None or len(raw.partition(b"\r\n\r\n")[2]) < length:
        chunk = client.recv(65536)
        if not chunk:
            break
        raw += chunk
        if length is None and b"\r\n\r\n" in raw:
            length = 0
            for line in raw.split(b"\r\n"):
                if line.lower().startswith(b"content-length:"):
                    try:
                        length = int(line.split(b":", 1)[1])
                    except ValueError:
                        length = 0
        if len(raw) > 1_048_576:
            break
    return raw


def handle(client: socket.socket, secret: str) -> None:
    with client, contextlib.suppress(OSError):
        client.settimeout(30)
        if not _peer_owned(client.getpeername()[1]):
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            request = build_upstream_request(_read_request(client), secret, int(time.time()))
        except ValueError:
            client.sendall(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
            return
        _forward(request, client)


def main() -> int:
    secret = os.environ.get("DASHBOARD_TAILSCALE_PROXY_SECRET", "")
    if not is_valid_proxy_secret(secret):
        print("refusing to start: invalid DASHBOARD_TAILSCALE_PROXY_SECRET", file=sys.stderr)
        return 2
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(LISTEN)
        server.listen(16)
        while True:
            client, _ = server.accept()
            threading.Thread(target=handle, args=(client, secret), daemon=True).start()


if __name__ == "__main__":
    raise SystemExit(main())
