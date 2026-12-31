"""Windows relay: tailscale serve -> WSL2 dashboard (#5530 Option A).

Verifies the peer socket is owned by tailscaled.exe (Session 0), strips client
proxy headers, stamps an HMAC assertion, forwards to 127.0.0.1:8321. Fails closed.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import socket
import subprocess
import sys
import time

BACKEND, LISTEN = ("127.0.0.1", 8321), ("127.0.0.1", 8322)


def _run(argv: list[str]) -> str:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=5, shell=False)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return ""
    return proc.stdout if proc.returncode == 0 else ""


def _tailscaled_pids() -> set[int]:
    pids = set()
    for line in _run(["tasklist.exe", "/FI", "IMAGENAME eq tailscaled.exe", "/FO", "CSV", "/NH"]).splitlines():
        p = [x.strip().strip('"') for x in line.split(",")]
        if len(p) >= 4 and p[0].lower() == "tailscaled.exe" and p[2] == "0" and p[1].isdigit():
            pids.add(int(p[1]))
    return pids


def _peer_owned(peer_port: int) -> bool:
    pids = _tailscaled_pids()
    return bool(pids) and any(
        len(p) >= 5
        and p[0].upper() == "TCP"
        and p[1] == f"127.0.0.1:{peer_port}"
        and p[3].upper() == "ESTABLISHED"
        and p[4].isdigit()
        and int(p[4]) in pids
        for p in (ln.split() for ln in _run(["netstat.exe", "-ano"]).splitlines())
    )


def _forward(raw: bytes, secret: str) -> bytes:
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("iso-8859-1").split("\r\n")
    all_h = dict(ln.split(":", 1) for ln in lines[1:] if ":" in ln)
    login, remote = (
        all_h.get("Tailscale-User-Login", "").strip(),
        all_h.get("X-Forwarded-For", "").strip().split(",")[0].strip(),
    )
    kept = [ln for ln in lines[1:] if not ln.lower().startswith(("x-rd-proxy-", "x-forwarded-for"))]
    ts = int(time.time())
    sig = hmac.new(secret.encode("ascii"), f"{ts}|{login}|{remote}".encode("ascii"), hashlib.sha256).hexdigest()
    request = (
        "\r\n".join([lines[0], *kept, f"X-RD-Proxy-Ts: {ts}", f"X-RD-Proxy-Auth: {sig}"]) + "\r\n\r\n"
    ).encode() + body
    with socket.create_connection(BACKEND, timeout=10) as up:
        up.sendall(request)
        return b"".join(iter(lambda: up.recv(65536), b""))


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
    with client:
        if not _peer_owned(client.getpeername()[1]):
            client.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
            return
        try:
            client.sendall(_forward(_read_request(client), secret))
        except (OSError, ValueError, UnicodeEncodeError):
            client.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")


def main() -> int:
    secret = os.environ.get("DASHBOARD_TAILSCALE_PROXY_SECRET", "")
    if not (32 <= len(secret) <= 256 and all(0x21 <= ord(c) <= 0x7E for c in secret)):
        print("refusing to start: invalid DASHBOARD_TAILSCALE_PROXY_SECRET", file=sys.stderr)
        return 2
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(LISTEN)
        server.listen(16)
        while True:
            client, _ = server.accept()
            handle(client, secret)


if __name__ == "__main__":
    raise SystemExit(main())
