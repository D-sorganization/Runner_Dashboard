"""sse-starlette 4.0 disconnect lifecycle and reachability for this repo (#5206).

`uv.lock` moved `sse-starlette` 3.8.0 -> 4.0.1, a major that reworked disconnect
detection and close-handler timing. Two things are pinned here:

1. The lifecycle itself, exercised through the MCP SDK's SSE transport (the only
   consumer of `sse-starlette` in this dependency set): a client that drops
   mid-stream must still end the server endpoint, run its cleanup and release
   the transport session.
2. The dependency trace, measured rather than assumed: `mcp` is a dev-group
   dependency, but importing its stdio client pulls `mcp.server.sse` and with it
   `sse_starlette`, so the bump is on the import path of every test process.
   No backend module imports `mcp`, so the shipped runtime is untouched.

The transport is driven directly through its ASGI callable: no port is opened,
nothing leaves the process, and the test is inert.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("mcp")
pytest.importorskip("sse_starlette")

import anyio  # noqa: E402
from mcp.server.sse import SseServerTransport  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent

SSE_SCOPE: dict[str, Any] = {
    "type": "http",
    "asgi": {"version": "3.0", "spec_version": "2.3"},
    "http_version": "1.1",
    "method": "GET",
    "scheme": "http",
    "path": "/sse",
    "raw_path": b"/sse",
    "query_string": b"",
    "root_path": "",
    "headers": [(b"host", b"127.0.0.1:8321"), (b"accept", b"text/event-stream")],
    "client": ("127.0.0.1", 54321),
    "server": ("127.0.0.1", 8321),
}


def _locked_versions() -> dict[str, str]:
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    return {pkg["name"]: pkg["version"] for pkg in lock["package"]}


async def test_sse_transport_cleans_up_when_client_drops_mid_stream() -> None:
    """A mid-stream disconnect must end the endpoint and release its session."""
    transport = SseServerTransport("/messages/")
    streamed: list[dict[str, Any]] = []
    connected = asyncio.Event()
    client_dropped = asyncio.Event()
    handler_finished = asyncio.Event()

    async def receive() -> dict[str, Any]:
        await client_dropped.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        streamed.append(message)
        if message.get("type") == "http.response.body" and b"event: endpoint" in (message.get("body") or b""):
            connected.set()

    async def endpoint(scope: dict[str, Any], receive_: Any, send_: Any) -> None:
        try:
            async with transport.connect_sse(scope, receive_, send_) as (read_stream, _write_stream):
                try:
                    while True:
                        await read_stream.receive()
                except anyio.EndOfStream:
                    return
        finally:
            handler_finished.set()

    serving = asyncio.create_task(endpoint(dict(SSE_SCOPE), receive, send))
    await asyncio.wait_for(connected.wait(), timeout=10)
    assert transport._read_stream_writers, "session must be tracked while the stream is live"

    client_dropped.set()
    await asyncio.wait_for(serving, timeout=10)

    assert handler_finished.is_set(), "the endpoint handler never returned after the disconnect"
    assert transport._read_stream_writers == {}, "disconnect left a session writer behind"
    assert transport._session_owners == {}, "disconnect left a session owner behind"
    assert any(b"event: endpoint" in (m.get("body") or b"") for m in streamed), "nothing was streamed before the drop"


def test_sse_starlette_is_loaded_by_the_mcp_stdio_client_import() -> None:
    """Dependency trace: the repo's own stdio MCP client loads sse-starlette eagerly."""
    probe = (
        "import importlib.metadata, sys, mcp.client.session, mcp.client.stdio; "
        "assert 'sse_starlette' in sys.modules, 'sse_starlette not imported'; "
        "assert 'mcp.server.sse' in sys.modules, 'mcp.server.sse not imported'; "
        "print(importlib.metadata.version('sse-starlette'))"
    )
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, cwd=str(REPO_ROOT))
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == _locked_versions()["sse-starlette"], (
        f"imported sse-starlette {result.stdout.strip()} does not match the uv.lock pin"
    )


def test_shipped_runtime_does_not_import_mcp() -> None:
    """Trace the other end: `mcp` stays a dev dependency, so production never loads the SSE transport."""
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev_group = pyproject["dependency-groups"]["dev"]
    assert any(req.startswith("mcp==") for req in dev_group), "mcp is no longer a dev-group dependency"
    shipped = [req for req in pyproject["project"]["dependencies"] if re.match(r"mcp\b", req)]
    assert not shipped, f"mcp moved into the shipped dependencies {shipped}: the SSE transport now ships"

    mcp_import = re.compile(r"^\s*(?:import|from)\s+mcp\b", re.MULTILINE)
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in (REPO_ROOT / "backend").rglob("*.py")
        if mcp_import.search(path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"backend modules import mcp, putting the SSE transport in the shipped app: {offenders}"
