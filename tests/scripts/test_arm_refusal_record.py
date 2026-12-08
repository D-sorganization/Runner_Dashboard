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


@pytest.mark.unit
def test_the_ejection_stamp_is_stored_when_supplied(tmp_path: Path) -> None:
    """#4994: the ledger must say when the queue ejected the head."""
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    wrote = mod.record_refusal(
        path,
        repo="D-sorganization/UpstreamDrift",
        pr=16375,
        head_sha="bfa8da01" + "0" * 32,  # pragma: allowlist secret
        reason="failed_checks",
        ejected_at="2026-12-07T09:00:00Z",
    )
    assert wrote is True
    row = json.loads(path.read_text(encoding="utf-8"))["D-sorganization/UpstreamDrift#16375@bfa8da010000"]
    assert row["ejected_at"] == "2026-12-07T09:00:00Z"
    assert row["recorded_at"]


@pytest.mark.unit
def test_a_flat_refusals_list_keeps_its_shape(tmp_path: Path) -> None:
    """The two consumers read both shapes, so a write must not flip one into the other."""
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    earlier = {"repo": "D-sorganization/UpstreamDrift", "pr": 1, "head_sha": "c" * 40, "reason": "kept"}
    path.write_text(json.dumps({"refusals": [earlier]}), encoding="utf-8")
    assert mod.record_refusal(
        path,
        repo="D-sorganization/UpstreamDrift",
        pr=16375,
        head_sha="bfa8da01" + "0" * 32,  # pragma: allowlist secret
        reason="failed_checks",
        ejected_at="2026-12-07T09:00:00Z",
    )
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["refusals"][0] == earlier
    assert payload["refusals"][-1]["pr"] == 16375
    assert payload["refusals"][-1]["ejected_at"] == "2026-12-07T09:00:00Z"


@pytest.mark.unit
def test_the_ledger_write_is_atomic_and_leaves_no_temporary_file(tmp_path: Path) -> None:
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    mod.record_refusal(
        path,
        repo="D-sorganization/UpstreamDrift",
        pr=16375,
        head_sha="bfa8da01" + "0" * 32,  # pragma: allowlist secret
        reason="failed_checks",
        ejected_at="2026-12-07T09:00:00Z",
    )
    # The suite's isolation fixture puts ``gh-config`` in this same directory.
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("arm-refusals")) == [path.name]


@pytest.mark.unit
def test_an_unreadable_ledger_is_an_error_and_is_not_clobbered(tmp_path: Path) -> None:
    """A corrupt ledger means unknown refusals: fail closed, never overwrite them."""
    mod = _load()
    path = tmp_path / "arm-refusals.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        mod.record_refusal(
            path,
            repo="D-sorganization/UpstreamDrift",
            pr=16375,
            head_sha="bfa8da01" + "0" * 32,  # pragma: allowlist secret
            reason="failed_checks",
        )
    assert path.read_text(encoding="utf-8") == "{not json"
