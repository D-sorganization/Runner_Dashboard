"""Version-controlled fleet CLI inventory script (issue #4843).

Regression/contract coverage for the three defects that made the untracked
OpenBot copy stall the lane-keeper check: unbounded probes (now hardened ssh
argv + wall-clock kill), oversized -EncodedCommand (now a stdin ScriptBlock
bootstrap), and partial probes clobbering fleet-cli-inventory-last.json (the
snapshot only refreshes when every host answered). Static contract tests run
everywhere; behaviour tests drive the real script through pwsh with a python
ssh stub (no network) and skip when PowerShell is absent.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "fleet-cli-inventory.ps1"
REGISTRY_PATH = REPO_ROOT / "backend" / "agent_remediation" / "provider_registry.py"

# cmd.exe refuses command lines longer than 8,191 characters; the whole point
# of the stdin bootstrap is that the ssh argv stays far below this ceiling.
CMD_EXE_LIMIT = 8191

PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell not available on this host")

FAKE_SSH = """
import json
import os
import sys
import time

argv = sys.argv[1:]
host = encoded = prev = ""
for tok in argv:
    if tok == "-EncodedCommand":
        encoded = "NEXT"
    elif encoded == "NEXT":
        encoded = tok
    elif not tok.startswith("-") and "=" not in tok and prev != "-o":
        host = tok
        break
    prev = tok
stdin = sys.stdin.read()
record = os.environ.get("FAKE_SSH_RECORD")
if record:
    with open(record, "w", encoding="utf-8") as fh:
        json.dump({"argv": argv, "host": host, "encoded_command": encoded, "stdin": stdin}, fh)
mode = os.environ.get("FAKE_SSH_MODE", "ok")
fail_host = os.environ.get("FAKE_SSH_FAIL_HOST", "")
if mode == "hang":
    time.sleep(60)
elif mode == "partial" and host == fail_host:
    sys.stderr.write("ssh: connect to host failed\\n")
    sys.exit(255)
print('FCLI_JSON:{"claude": true, "codex": true, "gemini": false, "agy": true, '
      '"cursor-agent": false, "grok": false, "qwen": true, "cline": false, '
      '"ollama": false, "jules": false}')
"""


def _script_text() -> str:
    assert SCRIPT_PATH.is_file(), f"{SCRIPT_PATH} must be version-controlled (issue #4843)"
    return SCRIPT_PATH.read_text(encoding="utf-8")


def _pwsh_run(*args: str, input_text: str | None = None, check: bool = False) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    return subprocess.run(
        [PWSH, "-NoProfile", "-NonInteractive", *args],
        input=input_text,
        capture_output=True,
        text=True,
        timeout=120,
        check=check,
    )


def _run_inventory(
    tmp_path: Path, extra_args: list[str], mode: str = "ok", fail_host: str = "", timeout: float = 120.0
) -> subprocess.CompletedProcess[str]:
    assert PWSH is not None
    stub = tmp_path / "fake_ssh.py"
    stub.write_text(FAKE_SSH, encoding="utf-8")
    env = dict(
        os.environ,
        FAKE_SSH_MODE=mode,
        FAKE_SSH_FAIL_HOST=fail_host,
        FAKE_SSH_RECORD=str(tmp_path / "ssh-record.json"),
    )
    argv = [
        PWSH,
        "-NoProfile",
        "-NonInteractive",
        "-File",
        str(SCRIPT_PATH),
        "-SshCommand",
        f"{sys.executable},{stub}",
        *extra_args,
    ]
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env)


def _report_from(stdout: str) -> dict[str, Any]:
    lines = [line for line in stdout.splitlines() if line.strip().startswith("{")]
    assert lines, f"script must print one JSON report document, got: {stdout!r}"
    report: dict[str, Any] = json.loads(lines[-1])
    return report


@pytest.mark.unit
def test_script_ships_hardened_ssh_options() -> None:
    text = _script_text()
    for option in ("BatchMode=yes", "ConnectTimeout=", "ServerAliveInterval=5", "ServerAliveCountMax=2"):
        assert option in text, f"ssh hardening flag {option!r} missing from {SCRIPT_PATH.name}"


@pytest.mark.unit
def test_script_uses_bounded_process_waits_with_kill() -> None:
    text = _script_text()
    assert "System.Diagnostics.Process" in text
    assert re.search(r"WaitForExit\(\s*\$", text), "probes must wait with a bounded millisecond deadline"
    assert re.search(r"\.Kill\(", text), "hung children must be killed at the wall-clock deadline"


@pytest.mark.unit
def test_script_delivers_payload_over_stdin_not_argv() -> None:
    text = _script_text()
    assert "[Console]::In.ReadToEnd()" in text, "remote bootstrap must read the probe script from stdin"
    assert "-EncodedCommand" in text


@pytest.mark.unit
def test_script_carries_no_private_topology() -> None:
    from private_topology_guard import scan_text

    assert not scan_text(_script_text())


@pytest.mark.unit
def test_default_cli_set_matches_provider_registry_probes() -> None:
    default = re.search(r"\[string\[\]\]\$Clis\s*=\s*@\(([^)]*)\)", _script_text())
    assert default, "script must declare a default CLI set parameter"
    shipped = set(re.findall(r"""['"]([^'"]+)['"]""", default.group(1)))
    registry_probes = set(re.findall(r"availability_probe=\(([^)]*)\)", REGISTRY_PATH.read_text(encoding="utf-8")))
    canonical = {name for group in registry_probes for name in re.findall(r"""['"]([^'"]+)['"]""", group)}
    assert shipped == canonical, (
        f"fleet-cli-inventory.ps1 CLI set {sorted(shipped)} drifted from provider_registry "
        f"availability_probe set {sorted(canonical)}"
    )


@needs_pwsh
@pytest.mark.unit
def test_bootstrap_executes_scriptblock_received_on_stdin() -> None:
    got = _pwsh_run("-Command", f". '{SCRIPT_PATH}'; Get-FleetCliBootstrap", check=True)
    bootstrap = got.stdout.strip()
    assert "[Console]::In.ReadToEnd()" in bootstrap
    assert len(bootstrap) < CMD_EXE_LIMIT

    encoded = _pwsh_run(
        "-Command",
        f". '{SCRIPT_PATH}'; Get-FleetCliEncodedBootstrap",
        check=True,
    ).stdout.strip()
    assert len(encoded) < CMD_EXE_LIMIT

    remote = _pwsh_run("-EncodedCommand", encoded, input_text="'alive:' + (40 + 2)")
    assert remote.returncode == 0, remote.stderr
    assert remote.stdout.strip() == "alive:42"


@needs_pwsh
@pytest.mark.unit
def test_probe_sends_hardened_argv_and_refreshes_snapshot(tmp_path: Path) -> None:
    snapshot = tmp_path / "fleet-cli-inventory-last.json"
    done = _run_inventory(
        tmp_path,
        ["-Hosts", "node-alpha", "-OutFile", str(snapshot)],
    )
    assert done.returncode == 0, done.stderr
    report = _report_from(done.stdout)
    assert report["complete"] is True
    assert report["probe_warnings"] == []
    assert report["summary"].startswith("ACTIVE: 4 | node-alpha=4")
    host = report["hosts"]["node-alpha"]
    assert host["online"] is True
    assert {k for k, v in host["clis"].items() if v} == {"claude", "codex", "agy", "qwen"}
    assert set(host["clis"]) == {
        "claude",
        "codex",
        "gemini",
        "agy",
        "cursor-agent",
        "grok",
        "qwen",
        "cline",
        "ollama",
        "jules",
    }

    record = json.loads((tmp_path / "ssh-record.json").read_text(encoding="utf-8"))
    argv = record["argv"]
    for option in ("BatchMode=yes", "ServerAliveInterval=5", "ServerAliveCountMax=2"):
        assert option in argv, f"ssh argv lost hardening flag {option!r}"
    assert any(tok.startswith("ConnectTimeout=") for tok in argv)
    assert record["host"] == "node-alpha"
    assert len(record["encoded_command"]) < CMD_EXE_LIMIT
    assert "Get-Command" in record["stdin"], "probe payload must travel over stdin, not argv"

    assert snapshot.is_file()
    assert json.loads(snapshot.read_text(encoding="utf-8"))["complete"] is True


@needs_pwsh
@pytest.mark.unit
def test_hung_probe_is_killed_at_wall_clock_deadline(tmp_path: Path) -> None:
    snapshot = tmp_path / "fleet-cli-inventory-last.json"
    snapshot.write_text('{"sentinel": true}', encoding="utf-8")
    started = time.monotonic()
    done = _run_inventory(
        tmp_path,
        ["-Hosts", "node-alpha", "-RemoteTimeoutSec", "2", "-OutFile", str(snapshot)],
        mode="hang",
        timeout=90,
    )
    elapsed = time.monotonic() - started
    assert done.returncode == 1, done.stderr
    assert elapsed < 20, f"probe ran unbounded: {elapsed:.1f}s for a 2s budget"
    report = _report_from(done.stdout)
    assert report["complete"] is False
    assert report["hosts"]["node-alpha"]["online"] is False
    assert any("timeout" in warning.lower() for warning in report["probe_warnings"])
    assert snapshot.read_text(encoding="utf-8") == '{"sentinel": true}', "partial probes must not clobber the snapshot"


@needs_pwsh
@pytest.mark.unit
def test_partial_probe_preserves_snapshot_and_reports_warnings(tmp_path: Path) -> None:
    snapshot = tmp_path / "fleet-cli-inventory-last.json"
    snapshot.write_text('{"sentinel": true}', encoding="utf-8")
    done = _run_inventory(
        tmp_path,
        ["-Hosts", "node-alpha,node-beta", "-OutFile", str(snapshot)],
        mode="partial",
        fail_host="node-alpha",
    )
    assert done.returncode == 1, done.stderr
    report = _report_from(done.stdout)
    assert report["complete"] is False
    assert len(report["probe_warnings"]) == 1
    assert "node-alpha" in report["probe_warnings"][0]
    assert report["hosts"]["node-beta"]["online"] is True
    assert snapshot.read_text(encoding="utf-8") == '{"sentinel": true}'
