"""Rotate two immutable, main-only Shepherd caches under the workflow singleton."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import requests

_PREFIX = "merge-shepherd-scan-v1-"
_SLOTS = (_PREFIX + "slot-a", _PREFIX + "slot-b")
_MAIN = "refs/heads/main"
_REPO_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LEGACY_KEY_RE = re.compile(r"^" + re.escape(_PREFIX) + r"[0-9]+-[0-9]+$")
_STATE_FILE_TYPES: dict[str, type[dict[str, Any]] | type[list[Any]]] = {
    ".merge-shepherd-scan-history.json": dict,
    ".merge-shepherd-holds-snapshot.json": dict,
    ".merge-shepherd-removal-receipts.json": list,
}
_DEFAULT_DELETE_POLL_ATTEMPTS = 10
_DEFAULT_DELETE_POLL_INTERVAL_S = 1.0


def _validate_repository(repository: object) -> str:
    if not isinstance(repository, str) or not _REPO_SLUG_RE.fullmatch(repository):
        raise ValueError(f"Invalid repository slug: {repository!r}")
    owner, name = repository.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(f"Invalid repository slug: {repository!r}")
    return repository


def validate_state_files(state_dir: Path) -> list[Path]:
    """Validate that Shepherd state files on disk are non-empty, well-typed JSON."""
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
            raw = path.read_text(encoding="utf-8")
            parsed = json.loads(raw) if raw.strip() else None
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ValueError(f"Shepherd state file contains invalid JSON: {name}") from exc
        if parsed is None:
            raise ValueError(f"Shepherd state file is empty: {name}")
        if not isinstance(parsed, expected_type):
            raise ValueError(f"Shepherd state file has invalid JSON root type: {name}")
        found.append(path)
    if not found:
        raise ValueError("No valid Shepherd state files found")
    return found


def _parse_created_at(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def _parse_inventory(data: object) -> list[tuple[dict[str, Any], datetime]]:
    if not isinstance(data, dict) or "actions_caches" not in data or "total_count" not in data:
        raise ValueError("Invalid Shepherd cache inventory payload")
    rows, total_count = data["actions_caches"], data["total_count"]
    if not isinstance(rows, list) or type(total_count) is not int or total_count < 0:
        raise ValueError("Invalid Shepherd cache inventory fields")
    if len(rows) != total_count or len(rows) > len(_SLOTS):
        raise ValueError("Unexpected Shepherd cache inventory")
    entries: list[tuple[dict[str, Any], datetime]] = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Shepherd cache slot")
        created_at = _parse_created_at(row.get("created_at"))
        if (
            row.get("ref") != _MAIN
            or not isinstance(row.get("key"), str)
            or row["key"] not in _SLOTS
            or type(row.get("id")) is not int
            or row["id"] <= 0
            or created_at is None
        ):
            raise ValueError("Invalid Shepherd cache slot")
        entries.append((row, created_at))
    return entries


def _fetch_inventory(session: requests.Session, url: str) -> list[tuple[dict[str, Any], datetime]]:
    params = {"ref": _MAIN, "key": _PREFIX + "slot-", "sort": "created_at", "direction": "desc"}
    response = session.get(url, params=params, timeout=15)
    response.raise_for_status()
    return _parse_inventory(response.json())


def _wait_for_deletion(
    session: requests.Session,
    url: str,
    deleted_id: int,
    target_key: str,
    surviving_id: int,
    attempts: int,
    interval_s: float,
    sleep: Callable[[float], None],
) -> None:
    """Confirm the recycled slot disappears from GitHub Cache API before reuse."""
    for attempt in range(attempts):
        entries = _fetch_inventory(session, url)
        ids, keys = {row["id"] for row, _ in entries}, {row["key"] for row, _ in entries}
        if surviving_id not in ids:
            raise ValueError("Surviving Shepherd cache slot disappeared during delete verification")
        if deleted_id not in ids and target_key not in keys:
            return
        if attempt + 1 < attempts:
            sleep(interval_s)
    raise TimeoutError(f"Deleted Shepherd cache slot {deleted_id} ({target_key}) still present after {attempts} polls")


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
    """Return the free key. Only recycle the older of two verified slots.

    A failed upload or cancellation must leave the last restored generation
    available. The common v1 restore prefix also works across rollout/revert.
    """
    repo = _validate_repository(repository)
    if not isinstance(restored, str):
        raise ValueError("Invalid restored Shepherd cache key")
    if type(delete_poll_attempts) is not int or delete_poll_attempts <= 0:
        raise ValueError("delete_poll_attempts must be a positive int")
    if isinstance(delete_poll_interval_s, bool) or delete_poll_interval_s < 0:
        raise ValueError("delete_poll_interval_s must be non-negative")
    validate_state_files(Path.cwd() if state_dir is None else Path(state_dir))

    url = f"https://api.github.com/repos/{repo}/actions/caches"
    entries = _fetch_inventory(session, url)
    if not entries:
        if restored and not _LEGACY_KEY_RE.fullmatch(restored):
            raise ValueError("Restored slot missing from inventory")
        return _SLOTS[0]

    if len(entries) == 2:
        if entries[0][1] == entries[1][1]:
            raise ValueError("Ambiguous Shepherd cache slot ordering: created_at timestamps tie")
        entries.sort(key=lambda item: item[1], reverse=True)

    current = entries[0][0]
    if current["key"] != restored:
        raise ValueError("Latest Shepherd state was not restored")
    target = _SLOTS[1] if restored == _SLOTS[0] else _SLOTS[0]
    if len(entries) == 2:
        older = entries[1][0]
        if older["key"] != target or older["id"] == current["id"]:
            raise ValueError("Ambiguous Shepherd cache slots")
        session.delete(f"{url}/{older['id']}", timeout=15).raise_for_status()
        _wait_for_deletion(
            session,
            url,
            older["id"],
            target,
            current["id"],
            delete_poll_attempts,
            delete_poll_interval_s,
            sleep or time.sleep,
        )
    return target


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
