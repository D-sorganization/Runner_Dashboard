"""Offline checks for the CLI boundary of the live receipt workers (#5395)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from staff import wip_gate_live_receipt as receipt

pytestmark = pytest.mark.unit

_REPO = "example/project"
_RUN = "receipt-test-1"
_SHA = "a" * 40


@pytest.mark.parametrize(
    ("flag", "override"),
    [
        (None, {}),
        ("0", {}),
        ("true", {}),
        ("1", {"--ref": "refs/heads/main"}),
        ("1", {"--ref": receipt.slot_ref("another-run", 0)}),
        ("1", {"--ref": receipt.slot_ref(_RUN, 1)}),
        ("1", {"--run-id": ""}),
        ("1", {"--run-id": "invalid/id"}),
        ("1", {"--worker": "unknown"}),
        ("1", {"--repo": "invalid"}),
        ("1", {"--repo": "org/.."}),
        ("1", {"--sha": _SHA[:7]}),
        ("1", {"--sha": "z" * 40}),
        ("1", {"--out": ""}),
        ("1", {"--barrier": ""}),
        ("1", {"--release": ""}),
    ],
)
def test_worker_refuses_before_any_side_effect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str | None, override: dict[str, str]
) -> None:
    if flag is None:
        monkeypatch.delenv(receipt.LIVE_ENV, raising=False)
    else:
        monkeypatch.setenv(receipt.LIVE_ENV, flag)
    worker_dir = tmp_path / "worker"
    worker_dir.mkdir()
    options = {
        "--run-id": _RUN,
        "--repo": _REPO,
        "--worker": "host-a",
        "--sha": _SHA,
        "--ref": receipt.slot_ref(_RUN, 0),
        "--barrier": str(worker_dir / "go"),
        "--release": str(worker_dir / "release"),
        "--out": str(worker_dir / "result.json"),
        **override,
    }
    wait = Mock(return_value=False)
    api = Mock(side_effect=AssertionError("unexpected GitHub call"))
    monkeypatch.setattr(receipt, "_wait_for", wait)
    monkeypatch.setattr(receipt, "_api", api)
    argv = ["--worker-create", *(arg for pair in options.items() for arg in pair)]
    assert receipt.main(argv) == 2
    wait.assert_not_called()
    api.assert_not_called()
    assert not list(worker_dir.iterdir())


def test_truncated_worker_diagnostic_keeps_http_status_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A conflict status beyond the 200-char diagnostic cut must survive into the report (#5410)."""
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_wait_for", lambda *args, **kwargs: True)
    noise = "x" * 300
    done = subprocess.CompletedProcess(["gh"], 1, "", f"{noise} gh: Reference already exists (HTTP 409)")
    monkeypatch.setattr(receipt, "_api", lambda *args, **kwargs: done)
    out = tmp_path / "result.json"
    code = receipt.main(
        [
            "--worker-create",
            "--run-id",
            _RUN,
            "--repo",
            _REPO,
            "--worker",
            "host-a",
            "--sha",
            _SHA,
            "--ref",
            receipt.slot_ref(_RUN, 0),
            "--barrier",
            str(tmp_path / "go"),
            "--release",
            str(tmp_path / "release"),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["rc"] == 1
    loser = receipt.CreateOutcome(
        worker="host-a",
        hostname=report["hostname"],
        pid=report["pid"],
        rc=report["rc"],
        sha="",
        detail=report["detail"],
    )
    assert receipt._is_ref_race(loser), f"truncation destroyed the conflict evidence: {report['detail']!r}"


def test_coordinator_passes_scoped_arguments_to_both_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(receipt.LIVE_ENV, "1")
    monkeypatch.setattr(receipt, "_wait_for", lambda *args, **kwargs: True)
    api = Mock(side_effect=[subprocess.CompletedProcess([], rc, "", "") for rc in (0, 422)])
    monkeypatch.setattr(receipt, "_api", api)

    def launch(command: list[str], **kwargs: object) -> Mock:
        assert receipt.main(command[3:]) == 0
        return Mock(**{"poll.return_value": None})

    monkeypatch.setattr(subprocess, "Popen", launch)
    shas = {"host-a": _SHA, "host-b": "b" * 40}
    ref = receipt.slot_ref(_RUN, 0)
    outcomes = receipt._process_contention(repo=_REPO, run_id=_RUN, ref=ref, shas=shas, run=subprocess.run, env={})
    assert [(o.worker, o.rc, o.killed) for o in outcomes] == [("host-a", 0, True), ("host-b", 422, False)]
    assert [c.kwargs["fields"] for c in api.call_args_list] == [[f"ref={ref}", f"sha={sha}"] for sha in shas.values()]
