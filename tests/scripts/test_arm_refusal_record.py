"""Every real arm refusal is stored, including a body hold (issue 4931)."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "arm_refusal_record.py"


def _load():
    spec = importlib.util.spec_from_file_location("arm_refusal_record", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
def test_body_hold_is_appended_without_sorting_or_replacing(tmp_path: Path) -> None:
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    path.write_text(
        json.dumps({"D-sorganization/AffineDrift#5890@fa33492b0924": {"reason": "kept"}}) + "\n",
        encoding="utf-8",
    )
    mod.record_refusal(
        path,
        repo="D-sorganization/Runner_Dashboard",
        pr=4926,
        head_sha="bcd38bb62136f43a983cca465820e26b20694f3e",  # pragma: allowlist secret
        reason="REFUSED body_hold: matched 'do not merge'",
    )
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert list(stored) == [
        "D-sorganization/AffineDrift#5890@fa33492b0924",
        "D-sorganization/Runner_Dashboard#4926@bcd38bb62136",
    ]
    assert stored["D-sorganization/AffineDrift#5890@fa33492b0924"]["reason"] == "kept"
    again = mod.record_refusal(
        path,
        repo="D-sorganization/Runner_Dashboard",
        pr=4926,
        head_sha="bcd38bb62136f43a983cca465820e26b20694f3e",  # pragma: allowlist secret
        reason="a later reason",
    )
    assert again is False
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert "later" not in stored["D-sorganization/Runner_Dashboard#4926@bcd38bb62136"]["reason"]


@pytest.mark.unit
def test_author_boilerplate_is_not_recorded(tmp_path: Path) -> None:
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    wrote = mod.record_refusal(
        path,
        repo="D-sorganization/UpstreamDrift",
        pr=16299,
        head_sha="c73635a82be81c6fe586130295d97173f22ebb48",  # pragma: allowlist secret
        reason="author handoff: Do not arm this head",
    )
    assert wrote is False
    assert not path.exists()
