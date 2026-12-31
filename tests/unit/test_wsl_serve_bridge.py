"""A NAT relay changes ports. Verify the original socket before crossing it (#5620)."""

import asyncio
import ssl
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import psutil
import pytest
import tailnet_identity as identity
from fastapi import FastAPI, Request

LOGIN = "operator@example.com"
IP = "100.64.0.7"
HEADERS = f"X-Forwarded-For: {IP}\r\nTailscale-User-Login: {LOGIN}\r\nX-Forwarded-Proto: https\r\n"


def test_windows_service_must_own_exact_reverse_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    from deploy.windows_serve_bridge import owns_socket

    client, listener = ("127.0.0.1", 50001), ("127.0.0.1", 8322)
    service = Mock()
    service.pid.return_value = 123
    lookup = Mock(return_value=service)
    monkeypatch.setattr(psutil, "win_service_get", lookup, raising=False)
    row = SimpleNamespace(pid=123, laddr=client, raddr=listener, status=psutil.CONN_ESTABLISHED)
    table = Mock(return_value=[row])
    monkeypatch.setattr(psutil, "net_connections", table)
    assert owns_socket(client, listener)
    lookup.assert_called_with("Tailscale")
    service.pid.side_effect = [123, 456]
    assert not owns_socket(client, listener)
    service.pid.side_effect = None
    assert not owns_socket(listener, client)
    assert not owns_socket(("127.0.0.1", 50002), listener)
    assert not owns_socket(client, ("127.0.0.2", 8322))
    row.pid = 456
    assert not owns_socket(client, listener)
    row.pid = 123
    row.status = psutil.CONN_CLOSE_WAIT
    assert not owns_socket(client, listener)
    table.side_effect = psutil.AccessDenied()
    assert not owns_socket(client, listener)


async def test_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from wsl_serve_bridge import start_bridge

    monkeypatch.delenv("DASHBOARD_WSL_BRIDGE_DIR", raising=False)
    assert await start_bridge(FastAPI()) is None
    monkeypatch.setenv("DASHBOARD_WSL_BRIDGE_DIR", "relative-dir")
    monkeypatch.setenv("DASHBOARD_TAILSCALE_WSL_WHOIS", "0")
    with pytest.raises(RuntimeError, match="requires WSL"):
        await start_bridge(FastAPI(), port=0)


def _certificates(folder: Path) -> None:
    for side in ("windows", "wsl"):
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                f"/CN={side}",
                "-config",
                str(Path(__file__).resolve().parents[2] / "deploy" / "windows_serve_bridge.cnf"),
                "-keyout",
                str(folder / f"{side}.key"),
                "-out",
                str(folder / f"{side}.crt"),
            ],
            check=True,
            capture_output=True,
        )


async def _request(port: int, headers: str = HEADERS, context: ssl.SSLContext | None = None) -> bytes:
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", port, ssl=context)
        try:
            writer.write(f"GET / HTTP/1.1\r\nHost: example.test\r\n{headers}Connection: close\r\n\r\n".encode())
            await writer.drain()
            return await reader.read()
        finally:
            writer.close()


async def test_nat_handoff_and_denials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from wsl_serve_bridge import start_bridge

    from deploy import windows_serve_bridge as windows

    # System req defaults can add a CA constraint twice or restrict both peers to code signing.
    defaults = tmp_path / "defaults.cnf"
    defaults.write_text(
        "[req]\ndistinguished_name=dn\nx509_extensions=ca\n[dn]\n[ca]\n"
        "basicConstraints=critical,CA:TRUE\nextendedKeyUsage=codeSigning\n",
        encoding="ascii",
    )
    monkeypatch.setenv("OPENSSL_CONF", str(defaults))
    _certificates(tmp_path)
    for key, value in {
        "DASHBOARD_WSL_BRIDGE_DIR": str(tmp_path),
        "DASHBOARD_TAILSCALE_AUTH": "1",
        "DASHBOARD_TAILSCALE_WSL_WHOIS": "1",
        "DASHBOARD_TAILSCALE_SELF_IPS": "100.64.0.1",
        "DASHBOARD_TAILSCALE_LOGINS": LOGIN,
        "WSL_DISTRO_NAME": "test",
    }.items():
        monkeypatch.setenv(key, value)
    cli = Mock(return_value='{"UserProfile":{"LoginName":"operator@example.com"}}')
    monkeypatch.setattr(identity, "run_windows_cli", cli)
    owner = Mock(return_value=True)
    monkeypatch.setattr(windows, "owns_socket", owner)
    app = FastAPI()

    @app.get("/")
    async def me(request: Request) -> list[str]:
        principal = identity.tailnet_principal(request)
        assert principal and request.client and request.client.host == IP
        return [principal.id, *principal.roles]

    server = await start_bridge(app, port=0)
    assert server is not None
    backend = server.servers[0].sockets[0].getsockname()
    try:
        assert backend[0] == "127.0.0.1"
        untrusted = ssl.create_default_context(cafile=str(tmp_path / "wsl.crt"))
        for wrong_certificate in (False, True):
            if wrong_certificate:
                untrusted.load_cert_chain(tmp_path / "wsl.crt", tmp_path / "wsl.key")
            try:
                assert not await _request(backend[1], context=untrusted)
            except (ConnectionError, ssl.SSLError):
                pass
        cli.assert_not_called()
        async with await windows.listen(tmp_path, port=0, backend_port=backend[1]) as bridge:
            host, port = bridge.sockets[0].getsockname()
            assert host == "127.0.0.1"
            result = await _request(port)
            assert b"200 OK" in result and b"tailscale:operator@example.com" in result and b"tailnet-approver" in result
            assert cli.call_count == 1 and cli.call_args.args[0][-1] == IP
            for headers in (
                "",
                HEADERS + f"X-Forwarded-For: {IP}\r\n",
                HEADERS + f"Tailscale-User-Login: {LOGIN}\r\n",
                HEADERS.replace(IP, "127.0.0.1"),
                HEADERS.replace(IP, f"{IP}, {IP}"),
                HEADERS.replace(LOGIN, "unknown@example.com"),
                HEADERS + "Tailscale-Funnel-Request: ?1\r\n",
                HEADERS.replace("https", "http"),
            ):
                assert b"401 Unauthorized" in await _request(port, headers)
            for response in (None, '{"UserProfile":{"LoginName":"unknown@example.com"}}'):
                cli.return_value = response
                assert b"401 Unauthorized" in await _request(port)
            owner.return_value = False
            cli.reset_mock()
            caplog.clear()
            try:
                assert not await _request(port)
            except ConnectionError:
                pass
            cli.assert_not_called()
        # Trust the wrong peer certificate to force a real handshake failure.
        owner.return_value = True
        (tmp_path / "wsl.crt").write_bytes((tmp_path / "windows.crt").read_bytes())
        async with await windows.listen(tmp_path, port=0, backend_port=backend[1]) as bridge:
            try:
                assert not await _request(bridge.sockets[0].getsockname()[1])
            except ConnectionError:
                pass
        cli.assert_not_called()
        assert [record.getMessage() for record in caplog.records if record.name == windows.__name__] == [
            "Serve bridge refused an unverified socket",
            "Serve bridge could not verify the WSL certificate",
        ]
    finally:
        await server.shutdown()
