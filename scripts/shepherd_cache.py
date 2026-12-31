"""Rotate two immutable, main-only Shepherd caches under the workflow singleton."""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

import requests

_PREFIX = "merge-shepherd-scan-v1-"
_SLOTS = (_PREFIX + "slot-a", _PREFIX + "slot-b")
_MAIN = "refs/heads/main"
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LEGACY_KEY_RE = re.compile(r"^" + re.escape(_PREFIX) + r"[0-9]+-[0-9]+$")
_NEXT_LINK_RE = re.compile(r';\s*rel=(?:"[^"]*\bnext\b[^"]*"|next\b)', re.IGNORECASE)
_STATE_FILE_TYPES: dict[str, type[dict[str, Any]] | type[list[Any]]] = {
    ".merge-shepherd-scan-history.json": dict,
    ".merge-shepherd-holds-snapshot.json": dict,
    ".merge-shepherd-removal-receipts.json": list,
}
MAX_STATE_BYTES = 1_048_576
_INVENTORY_PER_PAGE = 100
_DEFAULT_DELETE_POLL_ATTEMPTS = 10
_DEFAULT_DELETE_POLL_INTERVAL_S = 1.0
_DEFAULT_HTTP_MAX_ATTEMPTS = 3
_DEFAULT_HTTP_BACKOFF_S = 0.5
_MAX_HTTP_BACKOFF_S = 8.0


def _validate_positive_int(value: object, name: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _validate_finite_non_negative(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0.0:
        raise ValueError(f"{name} must be a finite non-negative number")
    return float(value)


def _validate_repository(repository: object) -> str:
    if not isinstance(repository, str) or not _REPO_SLUG_RE.fullmatch(repository):
        raise ValueError(f"Invalid repository slug: {repository!r}")
    owner, name = repository.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"Invalid repository slug: {repository!r}")
    return repository


def validate_state_files(state_dir: Path, *, max_state_bytes: int | None = None) -> list[Path]:
    """Validate that Shepherd state files on disk are bounded, non-empty, well-typed JSON."""
    limit = _validate_positive_int(MAX_STATE_BYTES if max_state_bytes is None else max_state_bytes, "max_state_bytes")
    if not state_dir.is_dir():
        raise ValueError(f"Shepherd state directory does not exist: {state_dir}")
    found: list[Path] = []
    for name, expected_type in _STATE_FILE_TYPES.items():
        path = state_dir / name
        if not (path.exists() or path.is_symlink()):
            continue
        if not path.is_file():
            raise ValueError(f"Shepherd state path is not a file: {name}")
        try:
            size = path.stat().st_size
            if size > limit:
                raise ValueError(f"Shepherd state file exceeds {limit} bytes: {name}")
            if size == 0:
                raise ValueError(f"Shepherd state file is empty: {name}")
            with path.open("rb") as fh:
                raw_bytes = fh.read(limit + 1)
        except OSError as exc:
            raise ValueError(f"Shepherd state file cannot be read: {name}") from exc
        if len(raw_bytes) > limit:
            raise ValueError(f"Shepherd state file exceeds {limit} bytes: {name}")
        try:
            raw = raw_bytes.decode("utf-8")
            parsed = json.loads(raw) if raw.strip() else None
        except (UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Shepherd state file contains invalid JSON: {name}") from exc
        if parsed is None:
            raise ValueError(f"Shepherd state file is empty: {name}")
        if not isinstance(parsed, expected_type):
            raise ValueError(f"Shepherd state file has invalid JSON root type: {name}")
        found.append(path)
    if not found:
        raise ValueError("No valid Shepherd state files found")
    return found


def _response_status(response: Any) -> int | None:
    status = getattr(response, "status_code", None)
    return status if type(status) is int else None


def _is_transient_status(status: int | None) -> bool:
    return status is not None and (status == 429 or 500 <= status <= 599)


def _header_value(response: Any, name: str) -> str | None:
    headers = getattr(response, "headers", None)
    if not isinstance(headers, Mapping):
        return None
    target = name.lower()
    return next(
        (v for k, v in headers.items() if isinstance(k, str) and k.lower() == target and isinstance(v, str)), None
    )


def _retry_delay_s(response: Any, attempt: int, backoff_s: float) -> float:
    raw = _header_value(response, "Retry-After")
    if raw is not None:
        try:
            parsed = float(raw.strip())
        except ValueError:
            parsed = -1.0
        if math.isfinite(parsed) and parsed >= 0.0:
            return min(parsed, _MAX_HTTP_BACKOFF_S)
    return min(backoff_s * (2**attempt), _MAX_HTTP_BACKOFF_S)


def _raise_http_error(response: Any, status: int) -> NoReturn:
    response.raise_for_status()
    raise requests.HTTPError(f"HTTP {status}", response=response)


def _request_with_retry(
    request_fn: Callable[[], requests.Response],
    *,
    allow_404: bool = False,
    max_attempts: int = _DEFAULT_HTTP_MAX_ATTEMPTS,
    backoff_s: float = _DEFAULT_HTTP_BACKOFF_S,
    sleep: Callable[[float], None] = time.sleep,
) -> requests.Response:
    """Execute an HTTP call with bounded retry/backoff on transient 429/5xx."""
    attempts = _validate_positive_int(max_attempts, "max_attempts")
    base_backoff = _validate_finite_non_negative(backoff_s, "backoff_s")
    for attempt in range(attempts):
        response = request_fn()
        status = _response_status(response)
        if allow_404 and status == 404:
            return response
        if status is not None and _is_transient_status(status):
            if attempt + 1 < attempts:
                sleep(_retry_delay_s(response, attempt, base_backoff))
                continue
            _raise_http_error(response, status)
        if status is not None and status >= 400:
            _raise_http_error(response, status)
        try:
            response.raise_for_status()
        except requests.HTTPError as exc:
            err_status = _response_status(exc.response)
            if allow_404 and err_status == 404:
                return response
            if _is_transient_status(err_status) and attempt + 1 < attempts:
                sleep(_retry_delay_s(exc.response, attempt, base_backoff))
                continue
            raise
        return response
    raise RuntimeError("Unreachable HTTP retry loop exit")  # pragma: no cover


def _has_next_page_link(response: Any) -> bool:
    link = _header_value(response, "Link")
    return bool(link and _NEXT_LINK_RE.search(link))


def _parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _parse_inventory(data: object, *, has_next_page: bool = False) -> list[tuple[dict[str, Any], datetime]]:
    if has_next_page:
        raise ValueError("Paginated Shepherd cache inventory is unsupported: next page link present")
    if not isinstance(data, dict) or "actions_caches" not in data or "total_count" not in data:
        raise ValueError("Invalid Shepherd cache inventory payload")
    rows, total_count = data["actions_caches"], data["total_count"]
    if not isinstance(rows, list) or type(total_count) is not int or total_count < 0:
        raise ValueError("Invalid Shepherd cache inventory fields")
    if len(rows) != total_count:
        raise ValueError(f"Incomplete Shepherd cache inventory: got {len(rows)} rows for total_count={total_count}")
    if total_count > len(_SLOTS):
        raise ValueError(f"Unexpected Shepherd cache inventory size: {total_count} exceeds {len(_SLOTS)} slots")
    entries: list[tuple[dict[str, Any], datetime]] = []
    seen_ids: set[int] = set()
    seen_keys: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Shepherd cache slot")
        created_at = _parse_created_at(row.get("created_at"))
        row_id, row_key = row.get("id"), row.get("key")
        if (
            row.get("ref") != _MAIN
            or not isinstance(row_key, str)
            or row_key not in _SLOTS
            or type(row_id) is not int
            or row_id <= 0
            or created_at is None
        ):
            raise ValueError("Invalid Shepherd cache slot")
        if row_id in seen_ids or row_key in seen_keys:
            raise ValueError("Duplicate Shepherd cache slot in inventory")
        seen_ids.add(row_id)
        seen_keys.add(row_key)
        entries.append((row, created_at))
    return entries


def _fetch_inventory(
    session: requests.Session, url: str, *, sleep: Callable[[float], None] = time.sleep
) -> list[tuple[dict[str, Any], datetime]]:
    params: dict[str, str | int] = {
        "ref": _MAIN,
        "key": _PREFIX + "slot-",
        "sort": "created_at",
        "direction": "desc",
        "per_page": _INVENTORY_PER_PAGE,
        "page": 1,
    }
    response = _request_with_retry(lambda: session.get(url, params=params, timeout=15), sleep=sleep)
    return _parse_inventory(response.json(), has_next_page=_has_next_page_link(response))


def _wait_for_deletion(
    session: requests.Session,
    url: str,
    deleted_id: int,
    target_key: str,
    surviving: tuple[int, str],
    attempts: int,
    interval_s: float,
    sleep: Callable[[float], None],
) -> None:
    """Confirm the recycled slot disappears from GitHub Cache API before reuse."""
    poll_attempts = _validate_positive_int(attempts, "delete_poll_attempts")
    poll_interval = _validate_finite_non_negative(interval_s, "delete_poll_interval_s")
    for attempt in range(poll_attempts):
        entries = _fetch_inventory(session, url, sleep=sleep)
        pairs = {(row["id"], row["key"]) for row, _ in entries}
        ids, keys = {row["id"] for row, _ in entries}, {row["key"] for row, _ in entries}
        if surviving not in pairs:
            raise ValueError("Surviving Shepherd cache slot disappeared during delete verification")
        if deleted_id not in ids and target_key not in keys:
            return
        if attempt + 1 < poll_attempts:
            sleep(poll_interval)
    raise TimeoutError(
        f"Deleted Shepherd cache slot {deleted_id} ({target_key}) still present after {poll_attempts} polls"
    )


def _recovery_key(restored: str, *, newest_key: str, taken: set[str]) -> str:
    """Publish a fresh unique key without deleting any inventoried slot."""
    stamp = time.time_ns()
    candidate = f"{_PREFIX}{stamp}-1"
    while candidate == restored or candidate in taken:
        stamp += 1
        candidate = f"{_PREFIX}{stamp}-1"
    print(
        f"::warning::Shepherd cache recovery: restored={restored or '(none)'}, "
        f"preserved newest={newest_key}, recycled=none, publishing={candidate}",
        file=sys.stderr,
    )
    return candidate


def _recycle_slot(
    session: requests.Session,
    url: str,
    row: dict[str, Any],
    surviving: tuple[int, str],
    poll_attempts: int,
    poll_interval_s: float,
    sleep_fn: Callable[[float], None],
) -> None:
    if row["id"] == surviving[0] or row["key"] == surviving[1]:
        raise ValueError("Ambiguous Shepherd cache slots")
    _request_with_retry(lambda: session.delete(f"{url}/{row['id']}", timeout=15), allow_404=True, sleep=sleep_fn)
    _wait_for_deletion(
        session, url, int(row["id"]), str(row["key"]), surviving, poll_attempts, poll_interval_s, sleep_fn
    )


def rotate(
    session: requests.Session,
    repository: str,
    restored: str,
    *,
    state_dir: Path | None = None,
    delete_poll_attempts: int = _DEFAULT_DELETE_POLL_ATTEMPTS,
    delete_poll_interval_s: float = _DEFAULT_DELETE_POLL_INTERVAL_S,
    sleep: Callable[[float], None] | None = None,
) -> str:
    """Return the key to save under, recycling only a verified ancestor.

    The older slot is recycled only when this run restored the newest
    inventoried slot, so the older slot is its ancestor. Recycling happens
    before the save, so a failed save loses that ancestor generation while
    the restored newest generation remains available. When the run did not
    restore the newest slot (compression-version mismatch, legacy or unique
    recovery entry), no slot is deleted: the newest slot's unrestored history
    is preserved and a fresh unique key is returned. A total miss
    (``restored == ""``, which actions/cache also reports for a failed
    restore) with slots present publishes nothing and returns an empty key:
    the save step skips it, so the near-empty state can never become the
    newest restored entry and permanently shadow the good slots.
    """
    repo = _validate_repository(repository)
    if not isinstance(restored, str):
        raise ValueError("Invalid restored Shepherd cache key")
    poll_attempts = _validate_positive_int(delete_poll_attempts, "delete_poll_attempts")
    poll_interval_s = _validate_finite_non_negative(delete_poll_interval_s, "delete_poll_interval_s")
    validate_state_files(Path.cwd() if state_dir is None else Path(state_dir))

    sleep_fn = sleep or time.sleep
    url = f"https://api.github.com/repos/{repo}/actions/caches"
    entries = _fetch_inventory(session, url, sleep=sleep_fn)
    if not entries:
        if restored and not _LEGACY_KEY_RE.fullmatch(restored):
            raise ValueError("Restored slot missing from inventory")
        return _SLOTS[0]

    if len(entries) == 2:
        if entries[0][1] == entries[1][1]:
            raise ValueError("Ambiguous Shepherd cache slot ordering: created_at timestamps tie")
        entries.sort(key=lambda item: item[1], reverse=True)

    current = entries[0][0]
    if current["key"] == restored:
        target = _SLOTS[1] if restored == _SLOTS[0] else _SLOTS[0]
        if len(entries) == 2:
            older = entries[1][0]
            if older["key"] != target or older["id"] == current["id"]:
                raise ValueError("Ambiguous Shepherd cache slots")
            _recycle_slot(
                session, url, older, (current["id"], current["key"]), poll_attempts, poll_interval_s, sleep_fn
            )
        return target

    # #5654: actions/cache only restores entries whose version (including the
    # compression method) matches this runner, while the REST inventory above
    # is not version-filtered. A runner that missed the newest slot therefore
    # restored the legacy entry, a unique recovery entry, the older slot, or
    # nothing. Its state does not contain the newest slot's history, so it
    # must not delete that slot (or any slot): publish a fresh unique key
    # outside the slot pair and preserve every inventoried slot untouched
    # (a total miss publishes nothing at all; see below).
    # A later run of the newest slot's own compression class restores that
    # slot and carries its history forward in the normal matched path.
    slot_keys = {str(row["key"]) for row, _ in entries}
    if restored == "":
        # actions/cache reports restore errors (service error, failed
        # download) as a miss and the step still succeeds. Publishing a
        # unique key here would make this run's near-empty state the newest
        # restored entry; every later run would restore it, publish another
        # unique key, and the good slots would never be restored or written
        # again. Publish nothing: the empty key makes the save step skip.
        print(
            f"::warning::Shepherd cache recovery: restored=(none), "
            f"preserved newest={current['key']}, recycled=none, publishing=none",
            file=sys.stderr,
        )
        return ""
    if _LEGACY_KEY_RE.fullmatch(restored) or restored in slot_keys:
        return _recovery_key(restored, newest_key=str(current["key"]), taken=slot_keys)

    raise ValueError("Latest Shepherd state was not restored")


def _require_env(name: str, *, allow_empty: bool = False) -> str:
    value = os.environ.get(name)
    if value is None or (not allow_empty and not value.strip()):
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def main() -> None:
    if _require_env("GITHUB_EVENT_NAME") != "schedule" or _require_env("GITHUB_REF") != _MAIN:
        raise ValueError("Cache rotation is restricted to scheduled main runs")
    token, repository = _require_env("GITHUB_TOKEN"), _require_env("GITHUB_REPOSITORY")
    restored, output_path = _require_env("RESTORED_KEY", allow_empty=True), _require_env("GITHUB_OUTPUT")
    workspace = os.environ.get("GITHUB_WORKSPACE", "").strip()
    state_dir = Path(workspace) if workspace else Path.cwd()
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {token}"
        key = rotate(session, repository, restored, state_dir=state_dir)
    with Path(output_path).open("a", encoding="utf-8") as output:
        output.write(f"key={key}\n")


if __name__ == "__main__":
    main()
