"""Observed-state refill on the fleet CLI inventory emitter (#5302, panel th_05d640687afb).

``coordination.lane_target.plan_observed_refill`` (#5315) is the policy; this module
covers the producer side the fleet actually runs: ``scripts/fleet-cli-inventory.ps1``
emitting its refill decision from observed lane and vacancy rows instead of the
installed-CLI counter. The two implementations must agree field for field, so every
case below is asserted against the Python policy's own output.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from coordination.lane_target import REFILL_HOST, observed_refill_payload

pytestmark = pytest.mark.unit

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
INVENTORY = REPO_ROOT / "scripts" / "fleet-cli-inventory.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell not available on this host")

#: One stub host answering five installed CLIs, so the counter path reports 5.
FAKE_SSH = """
import sys

for tok in sys.argv[1:]:
    if tok.startswith("-") or "=" in tok:
        continue
    if tok.startswith("-"):
        continue
print('FCLI_JSON:{"claude": true, "codex": true, "gemini": true, "agy": true, '
      '"cursor-agent": true, "grok": false, "qwen": false, "cline": false, '
      '"ollama": false, "jules": false, "muse": false}')
"""


def _lanes(*statuses: str) -> list[dict[str, Any]]:
    return [{"session": f"s{index}", "status": status} for index, status in enumerate(statuses)]


def _vacancies(*rows: tuple[str, str, int]) -> list[dict[str, Any]]:
    return [{"host": host, "kind": kind, "free_slots": slots} for host, kind, slots in rows]


def _flatten(payload: dict[str, Any]) -> dict[str, Any]:
    """The section shape ``Get-FleetCliLaneTarget`` emits, derived from the Python payload."""
    lane = dict(payload["lane_target"])
    lane["reviewer_reserve"] = payload["reviewer_reservation"]["reserve"]
    lane["reviewer_first_threshold"] = payload["reviewer_reservation"]["reviewer_first_threshold"]
    lane["refill"] = dict(payload["refill"])
    lane["observed"] = dict(payload["observed"])
    return lane


def _pwsh(command: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=timeout,
        input="",
    )


def _ps_observed(tmp_path: Path, lanes: list[dict[str, Any]], vacancies: list[dict[str, Any]]) -> str:
    state = tmp_path / "observed-state.json"
    state.write_text(json.dumps({"lanes": lanes, "vacancies": vacancies}), encoding="utf-8")
    return (
        f". '{INVENTORY.as_posix()}'; "
        f"$state = Get-Content -LiteralPath '{state.as_posix()}' -Raw | ConvertFrom-Json; "
        f"Get-FleetCliObservedRefill -Lanes @($state.lanes) -Vacancies @($state.vacancies) "
        f"-RefillHost '{REFILL_HOST}' | ConvertTo-Json -Compress -Depth 6"
    )


def _observed_refill(tmp_path: Path, lanes: list[dict[str, Any]], vacancies: list[dict[str, Any]]) -> dict[str, Any]:
    done = _pwsh(_ps_observed(tmp_path, lanes, vacancies))
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])


def _run_inventory(tmp_path: Path, extra_args: list[str]) -> dict[str, Any]:
    assert PWSH is not None
    stub = tmp_path / "fake_ssh.py"
    stub.write_text(FAKE_SSH, encoding="utf-8")
    argv = [
        PWSH,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(INVENTORY),
        "-SshCommand",
        f"{sys.executable},{stub}",
        "-Hosts",
        "probe-host",
        "-OutFile",
        str(tmp_path / "fleet-cli-inventory-last.json"),
        *extra_args,
    ]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=180, env=dict(os.environ), input="")
    lines = [line for line in done.stdout.splitlines() if line.strip().startswith("{")]
    assert lines, f"script must print one JSON report document, got: {done.stdout!r} {done.stderr!r}"
    return json.loads(lines[-1])


def test_script_declares_the_observed_state_input() -> None:
    text = INVENTORY.read_text(encoding="utf-8")
    assert "Get-FleetCliObservedRefill" in text
    assert "Read-FleetCliObservedState" in text
    assert "[string]$ObservedStateFile" in text


@needs_pwsh
@pytest.mark.parametrize(
    ("lanes", "vacancies"),
    [
        (_lanes(*(["live"] * 12)), _vacancies((REFILL_HOST, "implementer", 10))),
        (_lanes(*(["live"] * 18)), _vacancies((REFILL_HOST, "implementer", 10))),
        (_lanes(*(["live"] * 26)), _vacancies((REFILL_HOST, "implementer", 10))),
        (_lanes(*(["live"] * 10)), _vacancies(("offsite", "implementer", 4))),
        (
            _lanes(*(["live"] * 15 + ["stale", "ended"])),
            _vacancies((REFILL_HOST, "e2e", 2), (REFILL_HOST, "implementer", 5)),
        ),
        (_lanes(*(["live"] * 20)), _vacancies((REFILL_HOST, "e2e", 0))),
    ],
)
def test_observed_refill_matches_the_python_policy(tmp_path: Path, lanes, vacancies) -> None:
    expected = _flatten(observed_refill_payload(lanes, vacancies, host=REFILL_HOST))
    assert _observed_refill(tmp_path, lanes, vacancies) == expected


@needs_pwsh
def test_observed_refill_schedules_e2e_vacancies_first(tmp_path: Path) -> None:
    lanes = _lanes(*(["live"] * 12))
    vacancies = _vacancies((REFILL_HOST, "reviewer", 3), (REFILL_HOST, "end-to-end", 2))
    assert _observed_refill(tmp_path, lanes, vacancies)["refill"]["launch_kinds"] == [
        "end-to-end",
        "end-to-end",
        "reviewer",
        "reviewer",
        "reviewer",
    ]


@needs_pwsh
def test_observed_refill_unknown_lane_status_fails_closed(tmp_path: Path) -> None:
    lanes = _lanes(*(["live"] * 5 + ["weird-status"]))
    section = _observed_refill(tmp_path, lanes, _vacancies((REFILL_HOST, "implementer", 9)))
    assert section["observed"]["active_lanes"] == 6
    assert section["refill"]["deficit"] == 12


@needs_pwsh
def test_observed_refill_requires_the_refill_host(tmp_path: Path) -> None:
    state = tmp_path / "observed-state.json"
    state.write_text(json.dumps({"lanes": _lanes("live"), "vacancies": []}), encoding="utf-8")
    done = _pwsh(
        f". '{INVENTORY.as_posix()}'; "
        f"$state = Get-Content -LiteralPath '{state.as_posix()}' -Raw | ConvertFrom-Json; "
        f"Get-FleetCliObservedRefill -Lanes @($state.lanes) -Vacancies @($state.vacancies)"
    )
    assert done.returncode != 0, "an unscoped observed refill must fail closed, not guess a host"
    assert "RefillHost" in done.stderr


@needs_pwsh
@pytest.mark.parametrize(
    ("vacancy", "field"),
    [
        ({"host": REFILL_HOST, "kind": "e2e", "free_slots": -1}, "free_slots"),
        ({"host": REFILL_HOST, "kind": "e2e", "free_slots": 1.5}, "free_slots"),
        ({"host": REFILL_HOST, "kind": "e2e", "free_slots": True}, "free_slots"),
        ({"host": REFILL_HOST, "kind": "e2e", "free_slots": "3"}, "free_slots"),
        ({"host": "", "kind": "e2e", "free_slots": 1}, "vacancy host"),
        ({"host": REFILL_HOST, "kind": 7, "free_slots": 1}, "vacancy kind"),
    ],
)
def test_observed_refill_rejects_malformed_vacancy_rows(tmp_path: Path, vacancy, field) -> None:
    done = _pwsh(_ps_observed(tmp_path, _lanes("live"), [vacancy]))
    assert done.returncode != 0, f"a malformed {field} must raise, got {done.stdout!r}"
    assert field in done.stderr


@needs_pwsh
@pytest.mark.parametrize("status", [None, "", 3, True])
def test_observed_refill_rejects_malformed_lane_rows(tmp_path: Path, status) -> None:
    done = _pwsh(_ps_observed(tmp_path, [{"session": "s0", "status": status}], []))
    assert done.returncode != 0, f"a malformed lane status ({status!r}) must raise"
    assert "lane status" in done.stderr


@needs_pwsh
def test_report_refills_from_observed_state_when_given(tmp_path: Path) -> None:
    state = tmp_path / "observed-state.json"
    state.write_text(
        json.dumps(
            {
                "lanes": _lanes(*(["live"] * 12)),
                "vacancies": _vacancies((REFILL_HOST, "e2e", 2), (REFILL_HOST, "implementer", 4)),
            }
        ),
        encoding="utf-8",
    )
    report = _run_inventory(tmp_path, ["-RefillHost", REFILL_HOST, "-ObservedStateFile", str(state)])
    assert report["summary"].startswith("ACTIVE: 5")
    assert report["lane_target"]["active"] == 12
    assert report["lane_target"]["observed"] == {"lanes": 12, "active_lanes": 12, "vacancies": 2}
    assert report["lane_target"]["refill"]["e2e_free_slots"] == 2
    assert report["lane_target"]["refill"]["launch_kinds"] == [
        "e2e",
        "e2e",
        "implementer",
        "implementer",
        "implementer",
        "implementer",
    ]


@needs_pwsh
def _read_observed_state(tmp_path: Path, content: str | None) -> subprocess.CompletedProcess[str]:
    state = tmp_path / "observed-state.json"
    if content is not None:
        state.write_text(content, encoding="utf-8")
    return _pwsh(
        f". '{INVENTORY.as_posix()}'; "
        f"$s = Read-FleetCliObservedState -Path '{state.as_posix()}'; "
        f"@{{ lanes = @($s.lanes).Count; vacancies = @($s.vacancies).Count }} | ConvertTo-Json -Compress"
    )


@needs_pwsh
def test_read_observed_state_accepts_explicit_empty_collections(tmp_path: Path) -> None:
    done = _read_observed_state(tmp_path, '{"lanes": [], "vacancies": []}')
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout.strip().splitlines()[-1]) == {"lanes": 0, "vacancies": 0}


@needs_pwsh
@pytest.mark.parametrize(
    "content",
    [
        None,  # missing file
        "",  # empty file
        "   ",  # whitespace-only file
        "{",  # unparsable JSON
        "42",  # non-object document
        '"fleet"',  # string document
        "[]",  # array document
        "{}",  # object with neither key
        '{"vacancies": []}',  # missing lanes
        '{"lanes": []}',  # missing vacancies
        '{"lane": [], "vacancies": []}',  # misspelled lanes key
        '{"lanes": [], "vacancy": []}',  # misspelled vacancies key
        '{"lanes": null, "vacancies": []}',  # null lanes
        '{"lanes": [], "vacancies": null}',  # null vacancies
        '{"lanes": 42, "vacancies": []}',  # lanes is not an array
        '{"lanes": [], "vacancies": 42}',  # vacancies is not an array
        '{"lanes": {}, "vacancies": []}',  # lanes is an object, not an array
        '{"lanes": [], "vacancies": {}}',  # vacancies is an object, not an array
    ],
)
def test_read_observed_state_fails_closed_on_malformed_input(tmp_path: Path, content: str | None) -> None:
    done = _read_observed_state(tmp_path, content)
    assert done.returncode != 0, f"malformed observed state {content!r} must raise, got {done.stdout!r}"
    assert "observed state" in done.stderr.lower()


@needs_pwsh
def test_report_keeps_the_counter_decision_without_observed_state(tmp_path: Path) -> None:
    report = _run_inventory(tmp_path, ["-RefillHost", REFILL_HOST])
    assert report["lane_target"]["active"] == 5
    assert "launch_kinds" not in report["lane_target"]["refill"]
    assert "observed" not in report["lane_target"]
