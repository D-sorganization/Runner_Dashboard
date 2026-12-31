"""Windows-only Serve to WSL loopback stream bridge. Run explicitly with a credential directory."""

from __future__ import annotations

import argparse
import asyncio
import logging
import ssl
import sys
from pathlib import Path

import psutil

log = logging.getLogger(__name__)
_LOOPBACK = "127.0.0.1"


def owns_socket(client: tuple[str, int], listener: tuple[str, int]) -> bool:
    """Match both endpoints to the live Windows service, before the WSL relay changes ports."""
    if client[0] != _LOOPBACK or listener[0] != _LOOPBACK or client == listener:
        return False
    try:
        service = psutil.win_service_get("Tailscale")
        pid = service.pid()
        if not pid:
            return False
        owners = [
            row.pid
            for row in psutil.net_connections(kind="tcp4")
            if row.laddr == client and row.raddr == listener and row.status == psutil.CONN_ESTABLISHED
        ]
        return owners == [pid] and service.pid() == pid
    except (OSError, psutil.Error):
        return False


async def _pipe(source: asyncio.StreamReader, target: asyncio.StreamWriter) -> None:
    while data := await source.read(65536):
        target.write(data)
        await target.drain()


async def listen(folder: Path, *, port: int = 8322, backend_port: int = 8323) -> asyncio.Server:
    """Terminate neither HTTP nor WebSockets. Only the authenticated transport crosses NAT."""
    context = ssl.create_default_context(cafile=str(folder / "wsl.crt"))
    context.load_cert_chain(folder / "windows.crt", folder / "windows.key")

    async def forward(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        tasks: list[asyncio.Task[None]] = []
        try:
            if not await asyncio.to_thread(
                owns_socket, writer.get_extra_info("peername"), writer.get_extra_info("sockname")
            ):
                log.warning("Serve bridge refused an unverified socket")
                return
            if reader.at_eof() or writer.is_closing():
                return
            source, upstream = await asyncio.wait_for(
                asyncio.open_connection(_LOOPBACK, backend_port, ssl=context), timeout=5
            )
            tasks = [asyncio.create_task(_pipe(reader, upstream)), asyncio.create_task(_pipe(source, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except ssl.SSLCertVerificationError:
            log.warning("Serve bridge could not verify the WSL certificate")
        except OSError as exc:
            log.warning("Serve bridge could not connect to WSL (%s)", type(exc).__name__)
        finally:
            writer.close()
            if upstream:
                upstream.close()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    return await asyncio.start_server(forward, _LOOPBACK, port)


async def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("The Serve bridge must run on Windows")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    async with await listen(parser.parse_args().folder) as server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
