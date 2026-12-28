"""FakeRM checkout must win module discovery over a competing package (#5504).

A ``scripts``/``shared_scripts`` directory without ``__init__.py`` is only a
namespace portion: a regular package elsewhere on ``PYTHONPATH`` wins even
when the fake checkout is the working directory, so a test run outside the
usual harness could execute the real RM lease script. The probe below uses
``importlib.util.find_spec`` only -- it never executes either module.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tests.api.coordination_fake_rm import SCRIPTS, FakeRM

pytestmark = pytest.mark.unit

_PROBE = """
import importlib.util, json, sys
names = sys.argv[1].split(",")
out = {}
for name in names:
    spec = importlib.util.find_spec(name)
    out[name] = spec.origin if spec is not None else None
print(json.dumps(out))
"""


def _competing_checkout(root: Path) -> Path:
    """A regular package (with initializers) shadowing the fake names."""
    (root / "scripts").mkdir(parents=True)
    (root / "scripts" / "__init__.py").write_text("", encoding="utf-8")
    for name in SCRIPTS:
        (root / "scripts" / f"{name}.py").write_text('MARKER = "competing"\n', encoding="utf-8")
    (root / "shared_scripts").mkdir()
    (root / "shared_scripts" / "__init__.py").write_text("", encoding="utf-8")
    (root / "shared_scripts" / "agent_identity.py").write_text('AGENT_IDS = ("competing-agent",)\n', encoding="utf-8")
    return root


def _resolve_with_competing_on_path(fake_root: Path, competing: Path, names: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(competing)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    result = subprocess.run(
        [sys.executable, "-c", _PROBE, ",".join(names)],
        cwd=str(fake_root),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_fake_scripts_win_over_competing_regular_package(tmp_path: Path) -> None:
    fake = FakeRM(tmp_path / "rm")
    competing = _competing_checkout(tmp_path / "competing")
    names = [f"scripts.{name}" for name in SCRIPTS]
    origins = _resolve_with_competing_on_path(fake.root, competing, names)
    for name in SCRIPTS:
        expected = (fake.root / "scripts" / f"{name}.py").resolve()
        assert Path(origins[f"scripts.{name}"]).resolve() == expected


def test_fake_roster_wins_over_competing_regular_package(tmp_path: Path) -> None:
    fake = FakeRM(tmp_path / "rm")
    competing = _competing_checkout(tmp_path / "competing")
    origins = _resolve_with_competing_on_path(fake.root, competing, ["shared_scripts.agent_identity"])
    expected = (fake.root / "shared_scripts" / "agent_identity.py").resolve()
    assert Path(origins["shared_scripts.agent_identity"]).resolve() == expected


@pytest.mark.parametrize("bad_root", [True, "rm", 5504, None])
def test_fakerm_rejects_wrong_type_root(bad_root: object) -> None:
    with pytest.raises(TypeError):
        FakeRM(bad_root)  # type: ignore[arg-type]


def test_set_roster_contract(tmp_path: Path) -> None:
    fake = FakeRM(tmp_path / "rm")
    for bad in ("codex", ["codex"], (True,), (1,), (float("nan"),), (float("inf"),)):
        with pytest.raises(TypeError):
            fake.set_roster(bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="non-empty"):
        fake.set_roster(("",))
