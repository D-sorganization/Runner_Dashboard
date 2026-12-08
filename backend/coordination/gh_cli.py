"""Small synchronous ``gh api`` helper for coordination evidence lookups."""

from __future__ import annotations

import json
import subprocess  # noqa: S404
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from coordination.rm_scripts import _rm_env
from github_pagination import gh_cli_paginate
from github_rate_governor import (
    GitHubGovernorExhausted,
    acquire_before_github_call,
    looks_rate_limited_output,
    parse_gh_cli_retry_after_seconds,
    record_github_rate_limit,
)

GH_TIMEOUT_SECONDS = 20
WRITE_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})


def gh_api_json_all(path: str) -> list[Any]:
    """Paginated list fetch for coordination evidence (all pages, ``per_page=100``)."""
    return gh_cli_paginate(path, env=_rm_env(), timeout=GH_TIMEOUT_SECONDS)


def gh_api_json(path: str) -> Any:
    out = _run_gh_api(["gh", "api", path], f"gh api {path}").strip()
    if not out:
        raise RuntimeError(f"gh api {path} returned empty stdout")
    return json.loads(out)


def gh_api_json_all_etag(path: str, etag: str | None = None) -> tuple[str | None, list[Any] | None]:
    """Conditional first-page listing for the related-issue block (#4947).

    Sends ``If-None-Match`` when ``etag`` is known so an unchanged open-issues
    listing costs a 304 with no body. ``items`` is ``None`` for a 304; the caller
    then serves its last-good copy. A listing with more than one page falls back to
    ``gh_api_json_all`` because ETags do not span pages.

    Post: ``(new_etag, items)``; ``items is None`` exactly when GitHub answered 304.
    """
    args = ["gh", "api", "-i", _with_per_page(path), "-H", "Accept: application/vnd.github+json"]
    if etag:
        args += ["-H", f"If-None-Match: {etag}"]
    status, headers, body = _split_http_response(_run_gh_api(args, f"gh api -i {path}", allow_not_modified=True))
    new_etag = headers.get("etag") or etag
    if status == 304:
        return new_etag, None
    if status != 200:
        raise RuntimeError(f"gh api -i {path} returned HTTP {status}")
    if 'rel="next"' in headers.get("link", ""):
        return new_etag, gh_api_json_all(path)
    return new_etag, json.loads(body)


def _run_gh_api(args: list[str], label: str, *, allow_not_modified: bool = False) -> str:
    """Run one ``gh api`` invocation and return its stdout.

    Pre: ``allow_not_modified`` is set only by callers that use ``-i`` and parse
    the status line themselves (conditional GETs). ``gh api -i`` exits 1 for a
    ``304 Not Modified`` while still printing the response to stdout.
    Post: ``proc.stdout``. With ``allow_not_modified`` set, an exit-1 answer whose
    status line is 304 is success; every other non-zero exit raises ``RuntimeError``
    (recording a rate-limit backoff when the output shows one).
    """
    try:
        acquire_before_github_call()
    except GitHubGovernorExhausted as exc:
        raise RuntimeError(f"github rate governor exhausted; retry after {int(exc.retry_after_seconds)}s") from exc
    proc = subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        check=False,
        env=_rm_env(),
    )
    if proc.returncode != 0:
        if allow_not_modified and _split_http_response(proc.stdout)[0] == 304:
            return proc.stdout
        output = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
        if looks_rate_limited_output(output):
            retry_after = parse_gh_cli_retry_after_seconds(output)
            record_github_rate_limit(retry_after_seconds=retry_after)
        raise RuntimeError((proc.stderr or proc.stdout or f"{label} failed").strip()[:300])
    return proc.stdout


def _split_http_response(stdout: str) -> tuple[int, dict[str, str], str]:
    """Split ``gh api -i`` output into ``(status, lower-cased headers, body)``."""
    head, sep, body = stdout.partition("\r\n\r\n")
    if not sep:
        head, sep, body = stdout.partition("\n\n")
    lines = head.splitlines()
    status = 0
    if lines:
        parts = lines[0].split()
        if len(parts) >= 2 and parts[1].isdigit():
            status = int(parts[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        key, colon, value = line.partition(":")
        if colon:
            headers[key.strip().casefold()] = value.strip()
    return status, headers, body


def _with_per_page(path: str, per_page: int = 100) -> str:
    if "per_page=" in path:
        return path
    return f"{path}{'&' if '?' in path else '?'}per_page={per_page}"


def remove_issue_label(repo_full: str, issue: int, label: str) -> None:
    """Remove ``label`` from an issue (``DELETE .../issues/{n}/labels/{label}``).

    Pre: ``repo_full`` is ``owner/name``; ``issue`` is positive; ``label`` is non-empty.
    Post: the label is not on the issue (GitHub's 404 "Label does not exist" counts).
    Raises ``RuntimeError`` on any other failure.
    """
    if int(issue) <= 0 or not label.strip() or repo_full.count("/") != 1:
        raise ValueError("remove_issue_label needs owner/name, a positive issue and a label")
    path = f"/repos/{repo_full}/issues/{int(issue)}/labels/{quote(label, safe='')}"
    try:
        acquire_before_github_call()
    except GitHubGovernorExhausted as exc:
        raise RuntimeError(f"github rate governor exhausted; retry after {int(exc.retry_after_seconds)}s") from exc
    proc = subprocess.run(  # noqa: S603
        ["gh", "api", "-X", "DELETE", path],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        check=False,
        env=_rm_env(),
    )
    if proc.returncode == 0:
        return
    output = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
    if "HTTP 404" in output and "Label does not exist" in output:
        return
    if looks_rate_limited_output(output):
        record_github_rate_limit(retry_after_seconds=parse_gh_cli_retry_after_seconds(output))
    raise RuntimeError((output or f"gh api DELETE {path} failed").strip()[:300])


def gh_api_write(path: str, method: str, fields: Mapping[str, str] | None = None) -> Any:
    """One rate-governed ``gh api`` mutation (coordination closures, #4966).

    Pre: ``method`` is a write verb and no field name is blank.
    Post: the decoded response (``{}`` for a silent 204). Raises ``RuntimeError``
    on any gh failure, recording a rate-limit backoff when the output shows one.
    """
    verb = method.upper()
    if verb not in WRITE_METHODS:
        raise ValueError(f"gh_api_write needs a write method, got {method!r}")
    if any(not str(key).strip() for key in (fields or {})):
        raise ValueError("gh_api_write field names must not be blank")
    try:
        acquire_before_github_call()
    except GitHubGovernorExhausted as exc:
        raise RuntimeError(f"github rate governor exhausted; retry after {int(exc.retry_after_seconds)}s") from exc
    args = ["gh", "api", "-X", verb, path]  # noqa: S607
    for key, value in (fields or {}).items():
        args += ["-f", f"{key}={value}"]
    proc = subprocess.run(  # noqa: S603
        args,
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        check=False,
        env=_rm_env(),
    )
    if proc.returncode != 0:
        output = "\n".join(part for part in (proc.stderr, proc.stdout) if part)
        if looks_rate_limited_output(output):
            record_github_rate_limit(retry_after_seconds=parse_gh_cli_retry_after_seconds(output))
        raise RuntimeError((output or f"gh api {verb} {path} failed").strip()[:300])
    out = proc.stdout.strip()
    return json.loads(out) if out else {}
