"""Append real arm refusals without reordering existing keys (issue 4931).

The auto-arm worker shares the writer in ``backend/auto_arm_contract.py``;
this module is the lane-facing entrypoint for the same contract.
"""

from __future__ import annotations

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from auto_arm_contract import append_refusal, refusal_key  # noqa: E402

__all__ = ["record_refusal", "refusal_key"]


def record_refusal(
    path: Path,
    *,
    repo: str,
    pr: int,
    head_sha: str,
    reason: str,
    ejected_at: str | None = None,
) -> bool:
    """Store one real refusal. Author-handoff notes are not stored.

    Postcondition: an existing head is left unchanged. New heads are appended.
    The file is not sorted, its existing shape is preserved, and the write is
    atomic. ``ejected_at`` carries the queue's removal stamp for a
    ``github-merge-queue[bot]`` ejection (#4994).
    """
    return append_refusal(path, repo=repo, pr=pr, head_sha=head_sha, reason=reason, ejected_at=ejected_at)
