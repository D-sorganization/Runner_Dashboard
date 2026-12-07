"""Operator-host state seals for the API suite (issue #4977).

The Windows pre-push pytest hook must complete on self-hosted lanes. Two host
conditions changed ``tests/api`` behaviour away from what CI runners see; both
are sealed here, scoped to this directory (the process-wide env contract stays
in tests/conftest.py).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

_API_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _API_DIR.parent.parent

# staff.roles.roles_dir() walks into an operator's Repository_Management
# checkout (sibling dir, ~/Repositories, ~/.config). Live role definitions
# then change chat-turn reply parsing on self-hosted lanes, while CI runners
# resolve nothing and load only the shipped stubs. A missing override dir
# reproduces the CI shape; STAFF_SCHEMA_PATH is pinned to the bundled schema
# the same resolver falls back to on CI.
os.environ["STAFF_ROLES_DIR"] = str(_REPO_ROOT / "tests" / "api" / "no-staff-roles")
os.environ["STAFF_SCHEMA_PATH"] = str(_REPO_ROOT / "backend" / "staff" / "schema.json")


@pytest.fixture(autouse=True)
def _no_real_qwen_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host qwen Token Plan key makes staff.qwen_provider.qwen_available() probe
    shutil.which during /api/staff/roster rendering, breaking tests that patch it
    with a positional-only callable. CI runners export none of these."""
    for name in ("QWENCLOUD_TOKEN_PLAN_API_KEY", "BAILIAN_TOKEN_PLAN_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
