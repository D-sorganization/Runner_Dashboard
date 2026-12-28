"""Rotate two immutable, main-only Shepherd caches under the workflow singleton."""

from __future__ import annotations

import os
import re
from pathlib import Path

import requests

_PREFIX = "merge-shepherd-scan-v1-"
_SLOTS = (_PREFIX + "slot-a", _PREFIX + "slot-b")
_MAIN = "refs/heads/main"


def rotate(session: requests.Session, repository: str, restored: str) -> str:
    """Return the free key. Only recycle the older of two verified slots.

    A failed upload or cancellation must leave the last restored generation
    available. The common v1 restore prefix also works across rollout/revert.
    """
    url = f"https://api.github.com/repos/{repository}/actions/caches"
    response = session.get(
        url,
        params={"ref": _MAIN, "key": _PREFIX + "slot-", "sort": "created_at", "direction": "desc"},
        timeout=15,
    )
    response.raise_for_status()
    data = response.json()
    rows = data["actions_caches"]
    if len(rows) != data["total_count"] or len(rows) > len(_SLOTS):
        raise ValueError("Unexpected Shepherd cache inventory")
    for row in rows:
        if row["ref"] != _MAIN or row["key"] not in _SLOTS or type(row["id"]) is not int or row["id"] <= 0:
            raise ValueError("Invalid Shepherd cache slot")
    if not rows:
        if restored and not re.fullmatch(_PREFIX + r"[0-9]+-[0-9]+", restored):
            raise ValueError("Restored slot missing from inventory")
        return _SLOTS[0]

    current = rows[0]
    if current["key"] != restored:
        raise ValueError("Latest Shepherd state was not restored")
    target = _SLOTS[1] if restored == _SLOTS[0] else _SLOTS[0]
    if len(rows) == 2:
        older = rows[1]
        if older["key"] != target or older["id"] == current["id"]:
            raise ValueError("Ambiguous Shepherd cache slots")
        session.delete(f"{url}/{older['id']}", timeout=15).raise_for_status()
    return target


def main() -> None:
    if os.environ["GITHUB_EVENT_NAME"] != "schedule" or os.environ["GITHUB_REF"] != _MAIN:
        raise ValueError("Cache rotation is restricted to scheduled main runs")
    with requests.Session() as session:
        session.headers["Authorization"] = f"Bearer {os.environ['GITHUB_TOKEN']}"
        key = rotate(session, os.environ["GITHUB_REPOSITORY"], os.environ["RESTORED_KEY"])
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"key={key}\n")


if __name__ == "__main__":
    main()
