"""``cleanup_runner_workdir`` must not abort when it deletes an aged ``_temp`` tree.

Without ``-prune``, ``find`` descends into a directory the loop has already removed, exits
non-zero and, under ``set -Eeuo pipefail``, aborts the whole cleanup run.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from bash_host import find_bash

_SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "runner-cleanup.sh"
_BASH = find_bash()

pytestmark = pytest.mark.skipif(_BASH is None, reason="requires bash")


def _function(name: str) -> str:
    src = _SCRIPT.read_text(encoding="utf-8")
    start = src.index(f"{name}() {{")
    return src[start : src.index("\n}\n", start) + len("\n}\n")]


def test_aged_temp_tree_is_removed_without_failing_the_run(tmp_path: Path) -> None:
    temp = tmp_path / "runner" / "_work" / "_temp"
    nested = temp / "aged" / "inner"
    nested.mkdir(parents=True)
    (nested / "file").write_text("x", encoding="utf-8")
    fresh = temp / "fresh"
    fresh.mkdir()
    for path in (nested / "file", nested, temp / "aged"):
        os.utime(path, (1_600_000_000, 1_600_000_000))

    script = "\n".join(
        [
            "set -Eeuo pipefail",
            "DRY_RUN=0 RUNNER_WORK_DAYS=1 RUNNER_TEMP_DAYS=1 TOOL_CACHE_DAYS=1",
            "log() { :; }",
            _function("delete_path"),
            # Stall ``find`` after each hit in ``_temp`` so the loop deletes before ``find`` descends.
            'find() { local slow=(); [[ "$1" != */_temp ]] || slow=(-exec sleep 1 \\;); '
            'command find "$@" "${slow[@]}"; }',
            _function("cleanup_runner_workdir"),
            "cleanup_runner_workdir runner",
        ]
    )
    result = subprocess.run(  # noqa: S603
        [str(_BASH), "-c", script], cwd=tmp_path, capture_output=True, text=True, check=False, timeout=120
    )

    assert result.returncode == 0, result.stderr
    assert not (temp / "aged").exists()
    assert fresh.exists()
