"""Append real arm refusals without reordering existing keys (issue 4931)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path


def refusal_key(repo: str, pr: int, head_sha: str) -> str:
    return f"{repo}#{pr}@{head_sha[:12]}"


def record_refusal(path: Path, *, repo: str, pr: int, head_sha: str, reason: str) -> bool:
    """Store one real refusal. Author-handoff notes are not stored.

    Postcondition: an existing key is left unchanged. New keys are appended.
    The file is not sorted.
    """
    if reason.lower().startswith("author handoff:"):
        return False
    data: dict[str, dict[str, object]] = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    key = refusal_key(repo, pr, head_sha)
    if key in data:
        return False
    data[key] = {
        "repo": repo,
        "pr": pr,
        "head_sha": head_sha,
        "reason": reason,
        "recorded_at": datetime.now(UTC).isoformat(),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return True
