"""NVIDIA NIM provider-contract mock fixture and fail-closed tests (#5044).

The NIM registry row already ships inert (#5036). This slice pins the wire
contract in a mock fixture (no network, no key) and proves malformed or
privilege-escalating variants are rejected instead of being trusted.
"""

from __future__ import annotations

import copy
import json
import os
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

os.environ.setdefault("DASHBOARD_API_KEY", "test-key")

pytestmark = pytest.mark.unit

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "nvidia_nim_provider_contract.json"


def _fixture() -> dict:
    return json.loads(_FIXTURE.read_text(encoding="utf-8"))


def test_mock_fixture_matches_live_registry_contract() -> None:
    from agent_remediation.nvidia_nim_contract import nim_contract_from_registry  # noqa: PLC0415

    assert _fixture() == nim_contract_from_registry()


def test_mock_fixture_has_no_secret_value() -> None:
    text = _FIXTURE.read_text(encoding="utf-8")
    assert "nvapi-" not in text
    assert "NVIDIA_API_KEY=" not in text


def test_validate_accepts_fixture_and_returns_copy() -> None:
    from agent_remediation.nvidia_nim_contract import validate_nim_contract  # noqa: PLC0415

    payload = _fixture()
    result = validate_nim_contract(payload)
    assert result == payload
    assert result is not payload


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(enabled=True),
        lambda p: p.update(enabled="false"),
        lambda p: p.update(dispatch_mode="dashboard_local"),
        lambda p: p.update(auth_mode="none"),
        lambda p: p.update(private_ok=True),
        lambda p: p.update(logs_prompts=False),
        lambda p: p.update(trains_on_prompts=False),
        lambda p: p.update(dashboard_id="nvidia_nim"),
        lambda p: p.update(models=[]),
        lambda p: p.update(models=[""]),
        lambda p: p.update(models=["a", "a"]),
        lambda p: p.update(rpm_cap=0),
        lambda p: p.update(rpm_cap=True),
        lambda p: p.update(off_peak_windows=[[6, 6]]),
        lambda p: p.update(off_peak_windows=[[0, 25]]),
        lambda p: p.update(min_wall_time_seconds=0),
        lambda p: p.update(min_turns=0),
        lambda p: p.pop("private_ok"),
        lambda p: p.update(unexpected="x"),
        lambda p: p.update(setup_hint="key nvapi-abcdefghijklmnop"),
    ],
)
def test_validate_rejects_fail_open_variants(mutate: object) -> None:
    from agent_remediation.nvidia_nim_contract import validate_nim_contract  # noqa: PLC0415

    payload = copy.deepcopy(_fixture())
    mutate(payload)  # type: ignore[operator]
    with pytest.raises(ValueError):
        validate_nim_contract(payload)


def test_validate_rejects_non_dict() -> None:
    from agent_remediation.nvidia_nim_contract import validate_nim_contract  # noqa: PLC0415

    for bad in (None, [], "nvidia_nim_api", 42):
        with pytest.raises(ValueError):
            validate_nim_contract(bad)


def test_load_fixture_rejects_malformed_json(tmp_path: Path) -> None:
    from agent_remediation.nvidia_nim_contract import load_nim_contract_fixture  # noqa: PLC0415

    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError):
        load_nim_contract_fixture(bad)


def test_load_fixture_missing_file_fails_closed(tmp_path: Path) -> None:
    from agent_remediation.nvidia_nim_contract import load_nim_contract_fixture  # noqa: PLC0415

    with pytest.raises(ValueError):
        load_nim_contract_fixture(tmp_path / "missing.json")


def test_nim_registry_row_is_fail_closed() -> None:
    from agent_remediation.provider_registry import (  # noqa: PLC0415
        by_dashboard_id,
        cloud_mutation_allowed,
        private_ok_for,
        selectable_conductor_ids,
    )

    entry = by_dashboard_id()["nvidia_nim_api"]
    assert entry.enabled is False
    assert entry.dispatch_mode == "future"
    assert entry.cloud_mutation_allowed is False
    assert cloud_mutation_allowed("nvidia-nim") is False
    assert cloud_mutation_allowed("nvidia_nim_api") is False
    assert "nvidia-nim-api" not in selectable_conductor_ids()
    assert private_ok_for("nvidia-nim") is False
    assert entry.required_env == ("NVIDIA_API_KEY",)
