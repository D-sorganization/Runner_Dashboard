"""Read issue and PR lists with one concurrency budget per application event loop."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from functools import lru_cache

import gh_client
from github_pagination import decode_concatenated_json, merge_page_chunks

Cli = Callable[[list[str], int], Awaitable[tuple[int, str, str]]]


@lru_cache(maxsize=1)
def _slots(loop: asyncio.AbstractEventLoop) -> asyncio.Semaphore:
    # Both inventories run on the same loop. Never reuse a bound semaphore after restart.
    return asyncio.Semaphore(4)


async def run_gh(args: list[str], timeout: int = 30) -> tuple[int, str, str]:
    """Keep the fleet wrapper fallback for installations without pooled authentication."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "gh", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
    except FileNotFoundError:
        return 127, "", "gh CLI not found"
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return proc.returncode or 0, stdout.decode(errors="replace"), stderr.decode(errors="replace")
    except (TimeoutError, asyncio.CancelledError) as exc:
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return -1, "", "gh command timed out"


async def read_inventory(repo: str, query: str, cli: Cli) -> tuple[list[dict], str | None]:
    """Return every page or one repository error, never a partial success."""
    path = f"/repos/{repo}/{query}"
    async with _slots(asyncio.get_running_loop()):
        try:
            try:
                async with asyncio.timeout(60):
                    return [row async for row in gh_client.paginate(path, strict_list=True)], None
            except gh_client.GhAuthError:
                code, stdout, _ = await cli(["api", "--paginate", f"{path}&per_page=100"], 60)
                if code:
                    return [], f"{repo}: gh exit {code}"
                chunks = decode_concatenated_json(stdout)
                if not chunks or any(not isinstance(page, list) for page in chunks):
                    return [], f"{repo}: unexpected response shape"
                rows = merge_page_chunks(chunks)
                if any(not isinstance(row, dict) for row in rows):
                    return [], f"{repo}: unexpected row"
                return rows, None
        except (gh_client.GhClientError, TimeoutError, ValueError, OSError) as exc:
            return [], f"{repo}: {type(exc).__name__}"
