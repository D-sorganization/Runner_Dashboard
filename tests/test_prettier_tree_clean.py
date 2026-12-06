"""Guard: files the prettier hook already sees are clean on main (#4393).

``pre-commit`` runs Prettier over yaml, json, and markdown. Drift that lands
on main is replayed by every later push whose range contains that commit, and
the hook rejects the push. This test runs the Prettier version pinned by
``.pre-commit-config.yaml`` over the same tracked set and fails with the paths
Prettier would rewrite.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG = REPO_ROOT / ".pre-commit-config.yaml"

# pre-commit's identify defaults for the hook's types_or values.
_TYPE_SUFFIXES = {
    "markdown": {".md", ".markdown", ".mdown", ".mkdn", ".mkd"},
    "yaml": {".yaml", ".yml"},
    "json": {".json"},
}


def _prettier_hook() -> tuple[str, frozenset[str], re.Pattern[str]]:
    """Return ``(rev, types, exclude)`` from the mirrors-prettier hook."""
    lines = _CONFIG.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if "mirrors-prettier" in line)
    block: list[str] = []
    for line in lines[start + 1 :]:
        if line.startswith("  - repo:") or line.startswith("  # ="):
            break
        block.append(line)
    text = "\n".join(block)
    rev_match = re.search(r"^\s+rev:\s+v?([0-9]+\.[0-9]+\.[0-9]+)\s*$", text, re.MULTILINE)
    types_match = re.search(r"types_or:\s*\[([^\]]+)\]", text)
    exclude_match = re.search(r"exclude:\s*'([^']*)'", text)
    if rev_match is None or types_match is None or exclude_match is None:
        raise AssertionError("prettier hook is missing rev, types_or, or exclude")
    types = frozenset(part.strip() for part in types_match.group(1).split(",") if part.strip())
    return rev_match.group(1), types, re.compile(exclude_match.group(1))


def _npx() -> str:
    if os.name == "nt":
        found = shutil.which("npx.cmd")
        if found:
            return found
    found = shutil.which("npx")
    if found and not found.lower().endswith(".ps1"):
        return found
    pytest.skip("npx is not on PATH; cannot run the pinned prettier hook")


def _hook_files(types: frozenset[str], exclude: re.Pattern[str]) -> list[str]:
    unknown = types - _TYPE_SUFFIXES.keys()
    if unknown:
        raise AssertionError(f"prettier types_or has no suffix map: {sorted(unknown)}")
    suffixes = {suffix for name in types for suffix in _TYPE_SUFFIXES[name]}
    listed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
    )
    files = []
    for raw in listed.stdout.split(b"\0"):
        if not raw:
            continue
        path = raw.decode("utf-8")
        if Path(path).suffix.lower() not in suffixes:
            continue
        if exclude.search(path):
            continue
        files.append(path)
    return files


def _relative(path: str) -> str:
    candidate = Path(path)
    if candidate.is_absolute():
        try:
            candidate = candidate.relative_to(REPO_ROOT)
        except ValueError:
            return path.replace("\\", "/")
    return candidate.as_posix()


def _dirty(rev: str, types: frozenset[str], tracked: set[str]) -> list[str]:
    """One Prettier process: globs keep the command line short on Windows."""
    suffixes = sorted({suffix for name in types for suffix in _TYPE_SUFFIXES[name]})
    globs = [f"**/*{suffix}" for suffix in suffixes]
    result = subprocess.run(
        [
            _npx(),
            "--yes",
            f"prettier@{rev}",
            "--check",
            "--ignore-unknown",
            "--no-error-on-unmatched-pattern",
            *globs,
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode == 0:
        return []
    warned = [
        _relative(line.removeprefix("[warn] ").strip())
        for line in f"{result.stdout}\n{result.stderr}".splitlines()
        if line.startswith("[warn] ")
    ]
    dirty = sorted(path for path in warned if path in tracked)
    if dirty:
        return dirty
    detail = result.stderr.strip() or result.stdout.strip() or f"prettier exited {result.returncode}"
    return [detail]


def test_prettier_hook_inputs_are_clean() -> None:
    rev, types, exclude = _prettier_hook()
    files = _hook_files(types, exclude)
    assert files, "prettier hook matched no tracked files; the guard would pass vacuously"
    dirty = _dirty(rev, types, set(files))
    assert not dirty, f"prettier {rev} would rewrite {len(dirty)} hook file(s):\n" + "\n".join(dirty)
