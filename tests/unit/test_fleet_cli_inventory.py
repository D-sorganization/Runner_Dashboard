"""Version-controlled fleet CLI inventory script (issues #4843, #4866).

Regression/contract coverage for the three defects that made the untracked
OpenBot copy stall the lane-keeper check: unbounded probes (now hardened ssh
argv + wall-clock kill), oversized -EncodedCommand (now a stdin ScriptBlock
bootstrap), and partial probes clobbering fleet-cli-inventory-last.json (the
snapshot only refreshes when every host answered).

#4866 ported the live transport fix: OpenSSH-for-Windows intermittently fails
to deliver stdin EOF to a PowerShell-default host, so the stdin bootstrap hung
probes until the wall-clock deadline. The default transport is now stdin-free
(gzip+base64 payload inlined into -EncodedCommand, launched with ssh -n); the
148-char stdin bootstrap survives only as the fallback when the inline remote
command would exceed the remote shell's character budget. Static contract
tests run everywhere; behaviour tests drive the real script through pwsh with
a python ssh stub (no network) and skip when PowerShell is absent.
"""

from __future__ import annotations

import base64
import gzip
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
SESSION_SCRIPT_PATH = REPO_ROOT / "scripts" / "fleet-cli-session-inventory.ps1"
REGISTRY_PATH = REPO_ROOT / "backend" / "agent_remediation" / "provider_registry.py"

# cmd.exe refuses command lines longer than 8,191 characters; the whole point
# of the stdin bootstrap is that the ssh argv stays far below this ceiling.
CMD_EXE_LIMIT = 8191

PWSH = shutil.which("pwsh") or shutil.which("powershell")
needs_pwsh = pytest.mark.skipif(PWSH is None, reason="PowerShell not available on this host")
PS51 = shutil.which("powershell")
needs_ps51 = pytest.mark.skipif(PS51 is None, reason="Windows PowerShell 5.1 not available on this host")

FAKE_SSH = """
import json
import os
import sys
import time

argv = sys.argv[1:]
host = ""
rest = []
prev = ""
for i, tok in enumerate(argv):
    if tok.startswith("-") or "=" in tok or prev == "-o":
        prev = tok
        continue
    host = tok
    rest = argv[i + 1:]
    break
command = " ".join(rest)
encoded = command.split("-EncodedCommand", 1)[1].strip() if "-EncodedCommand" in command else ""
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
      '"ollama": false, "jules": false, "muse": false}')
"""


def _script_text() -> str:
    assert SCRIPT_PATH.is_file(), f"{SCRIPT_PATH} must be version-controlled (issue #4843)"
    return SCRIPT_PATH.read_text(encoding="utf-8")


def _decode_encoded_command(encoded: str) -> str:
    return base64.b64decode(encoded).decode("utf-16-le")


def _inline_payload(bootstrap: str) -> str:
    match = re.search(r"FromBase64String\('([^']+)'\)", bootstrap)
    assert match, "inline bootstrap must embed the base64 gzip payload"
    return gzip.decompress(base64.b64decode(match.group(1))).decode("utf-8")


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
    # stdin is closed for the pwsh process itself: the inline transport must not
    # depend on it, and the fallback path only feeds the stub's own stdin pipe.
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, env=env, input="")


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
def test_script_keeps_stdin_bootstrap_as_fallback() -> None:
    text = _script_text()
    assert "[Console]::In.ReadToEnd()" in text, (
        "the 148-char stdin bootstrap must survive as the budget-constrained fallback (#4866)"
    )
    assert "-EncodedCommand" in text


@pytest.mark.unit
def test_script_defaults_to_stdin_free_inline_transport() -> None:
    text = _script_text()
    for marker in ("GZipStream", "FromBase64String", "'-n'", "RemoteArgvCharBudget"):
        assert marker in text, f"#4866 inline transport marker {marker!r} missing from {SCRIPT_PATH.name}"


@pytest.mark.unit
def test_script_bounds_inline_command_below_remote_shell_limit() -> None:
    text = _script_text()
    default_budget = re.search(r"\[int\]\$RemoteArgvCharBudget\s*=\s*(\d+)", text)
    assert default_budget, "script must declare a default remote-command character budget"
    assert int(default_budget.group(1)) <= CMD_EXE_LIMIT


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
        "muse",
    }

    record = json.loads((tmp_path / "ssh-record.json").read_text(encoding="utf-8"))
    argv = record["argv"]
    for option in ("BatchMode=yes", "ServerAliveInterval=5", "ServerAliveCountMax=2"):
        assert option in argv, f"ssh argv lost hardening flag {option!r}"
    assert any(tok.startswith("ConnectTimeout=") for tok in argv)
    assert record["host"] == "node-alpha"

    # #4866 default transport: stdin-free inline command, launched with ssh -n.
    assert "-n" in argv, "inline probes must launch with ssh -n (never await stdin EOF)"
    assert record["stdin"] == "", "the default probe must not depend on stdin delivery at all"
    bootstrap = _decode_encoded_command(record["encoded_command"])
    assert len(record["encoded_command"]) < CMD_EXE_LIMIT
    assert "Get-Command" in _inline_payload(bootstrap), "payload must travel gzip+base64 inside the argv"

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


@needs_pwsh
@pytest.mark.unit
def test_inline_bootstrap_executes_payload_without_stdin() -> None:
    payload = "Set-Variable -Name answer -Value (40 + 2); Write-Output $answer"
    encoded = _pwsh_run(
        "-Command",
        f". '{SCRIPT_PATH}'; Get-FleetCliInlineEncodedCommand -Payload '{payload}'",
        check=True,
    ).stdout.strip()
    assert len(encoded) < CMD_EXE_LIMIT
    # stdin arrives already closed: an EOF-dependent transport cannot pass this.
    got = _pwsh_run("-EncodedCommand", encoded, input_text="", check=True)
    assert got.stdout.strip() == "42"


@needs_pwsh
@pytest.mark.unit
def test_tight_argv_budget_falls_back_to_stdin_bootstrap(tmp_path: Path) -> None:
    snapshot = tmp_path / "fleet-cli-inventory-last.json"
    done = _run_inventory(
        tmp_path,
        ["-Hosts", "node-alpha", "-RemoteArgvCharBudget", "200", "-OutFile", str(snapshot)],
    )
    assert done.returncode == 0, done.stderr
    record = json.loads((tmp_path / "ssh-record.json").read_text(encoding="utf-8"))
    assert "-n" not in record["argv"], "the stdin fallback must not add the -n flag"
    bootstrap = _decode_encoded_command(record["encoded_command"])
    assert bootstrap == "& ([ScriptBlock]::Create([Console]::In.ReadToEnd()))"
    assert "Get-Command" in record["stdin"], "budget-constrained hosts still receive the payload on stdin"
    assert _report_from(done.stdout)["complete"] is True


@needs_pwsh
@pytest.mark.unit
def test_probe_payload_never_scans_session_directories() -> None:
    payload = _pwsh_run(
        "-Command",
        f". '{SCRIPT_PATH}'; New-FleetCliProbePayload -Clis @('claude')",
        check=True,
    ).stdout
    for banned in ("Get-CimInstance", "session.log", "Get-Content", ".rd-sessions"):
        assert banned not in payload, (
            f"#4866 root cause 1: {banned!r} must not re-enter the version-controlled probe payload"
        )


@pytest.mark.unit
def test_script_ships_windows_powershell_51_argv_fallback() -> None:
    assert "Set-FleetCliArgumentList" in _script_text(), (
        "#4866: 5.1 hosts have no ProcessStartInfo.ArgumentList; the builder must fall back"
    )


@needs_ps51
@pytest.mark.unit
def test_probe_start_survives_windows_powershell_51() -> None:
    # The hub ships powershell.exe 5.1 where $psi.ArgumentList is null; a probe
    # start there must build argv via the quoted fallback, not crash.
    assert PS51 is not None
    command = (
        f". '{SCRIPT_PATH}'; "
        "if (-not (Get-Command ssh -ErrorAction SilentlyContinue)) { Write-Output 'SKIP'; exit };"
        "$probe = [System.Diagnostics.ProcessStartInfo]::new(); "
        "Set-FleetCliArgumentList -StartInfo $probe -Arguments @('a','b c'); "
        "$rendered = if ($null -ne $probe.ArgumentList) { ($probe.ArgumentList -join '~') } else { $probe.Arguments }; "
        "Write-Output ('ARGS:' + $rendered); "
        "$plan = New-FleetCliSshArgv -HostName 'node-unreachable.invalid' -SshCommand @('ssh') "
        "-ConnectTimeoutSec 2 -RemoteShell 'powershell' -Payload 'Write-Output 1' -RemoteArgvCharBudget 8191; "
        "try { [void](Start-FleetCliProbe -HostName 'node-unreachable.invalid' -Plan $plan); Write-Output 'STARTED' } "
        "catch { Write-Output ('START-FAIL: ' + $_.Exception.Message) }"
    )
    got = subprocess.run(
        [PS51, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert got.returncode == 0, got.stderr
    if "SKIP" in got.stdout:
        pytest.skip("ssh client not available on this host")
    assert "START-FAIL" not in got.stdout, got.stdout
    assert "STARTED" in got.stdout
    assert "ARGS:" in got.stdout
    assert ('"b c"' in got.stdout) or ("b~c" in got.stdout), f"argv fallback mangled quoting: {got.stdout!r}"


# --- #5003: benign agy / Claude Code SDK startup noise must not surface --------
#
# The session scan that extracts last_line/error lives in the remote-probe
# here-string of fleet-cli-session-inventory.ps1 (it was split out of
# fleet-cli-inventory.ps1 in #4968). These tests extract that shipped payload
# and execute it against a throwaway USERPROFILE so the real selection logic is
# exercised without ssh or network.

BENIGN_AGY_BLOCK = [
    "starting agy worker",
    "Status: ready",
    "agy.exe : Status: running",
    "At line:1 char:1",
    "+ agy --interactive",
    "+ CategoryInfo : NotSpecified: (Status: running:String) [], RemoteException",
    "+ FullyQualifiedErrorId : NativeCommandError",
]
SDK_MODEL_WARNING = '[claude-code:unrecognized_model] {"model":"deepseek-chat","query_source":"sdk"}'


def _session_remote_probe() -> str:
    text = SESSION_SCRIPT_PATH.read_text(encoding="utf-8")
    match = re.search(
        r"\$remoteProbe\s*=\s*@'\r?\n(.*?)\r?\n'@\.Replace\('__HOURS__'",
        text,
        re.DOTALL,
    )
    assert match, "fleet-cli-session-inventory.ps1 must expose the remote probe here-string"
    return match.group(1).replace("__HOURS__", "36")


def _run_session_probe(
    tmp_path: Path,
    sessions: dict[str, list[str]],
    provider: str = "claude",
    state_fields: dict[str, object] | None = None,
) -> dict[str, dict[str, Any]]:
    profile = tmp_path / "profile"
    for sid, lines in sessions.items():
        session_dir = profile / ".rd-sessions" / sid
        session_dir.mkdir(parents=True, exist_ok=True)
        (session_dir / "state.json").write_text(
            json.dumps(
                {
                    "session_id": sid,
                    "status": "exited",
                    "provider": provider,
                    "model": "deepseek-chat",
                    "pid": 0,
                    **(state_fields or {}),
                }
            ),
            encoding="utf-8",
        )
        (session_dir / "session.log").write_text("\n".join(lines) + "\n", encoding="utf-8")

    probe = _session_remote_probe()
    done = _pwsh_run("-Command", f"$env:USERPROFILE = '{profile.as_posix()}'; " + probe)
    assert done.returncode == 0, done.stderr
    lines = [line for line in done.stdout.splitlines() if line.strip().startswith("{")]
    assert lines, f"remote probe must print a JSON envelope, got: {done.stdout!r}"
    payload = json.loads(lines[-1])
    rows = payload["rows"]
    if isinstance(rows, dict):
        rows = [rows]
    return {row["session_id"]: row for row in rows}


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_passes_effort_from_session_metadata(tmp_path: Path) -> None:
    rows = _run_session_probe(
        tmp_path,
        {"sess-effort": ["waiting for next task"]},
        state_fields={"effort": "low", "reasoning_effort": "low"},
    )
    row = rows["sess-effort"]
    assert row["effort"] == "low"
    assert row["reasoning_effort"] == "low"


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_passes_muse_effort_and_legacy_effort_key(tmp_path: Path) -> None:
    rows = _run_session_probe(
        tmp_path,
        {"sess-muse-effort": ["waiting for next task"]},
        provider="muse",
        state_fields={"effort": "xhigh"},
    )
    row = rows["sess-muse-effort"]
    assert row["effort"] == "xhigh"
    assert row["reasoning_effort"] == "xhigh"


@needs_pwsh
@pytest.mark.unit
@pytest.mark.parametrize("invalid_effort", [True, 3.5, "invalid-level", None, float("nan"), float("inf")])
def test_session_inventory_rejects_noncanonical_effort_metadata(
    tmp_path: Path, invalid_effort: object
) -> None:
    rows = _run_session_probe(
        tmp_path,
        {"sess-invalid-effort": ["waiting for next task"]},
        state_fields={"reasoning_effort": invalid_effort},
    )
    row = rows["sess-invalid-effort"]
    assert row["effort"] == ""
    assert row["reasoning_effort"] == ""


@pytest.mark.unit
@pytest.mark.parametrize(
    "launcher,effort_variable",
    [
        ("launch-claude-api-lane.ps1", "$Effort"),
        ("launch-claude-sub-lane.ps1", "$Effort"),
        ("launch-muse-lane.ps1", "$ReasoningEffort"),
    ],
)
def test_effort_capable_launchers_persist_both_effort_keys(launcher: str, effort_variable: str) -> None:
    launcher_path = REPO_ROOT / "scripts" / "launchers" / launcher
    text = launcher_path.read_text(encoding="utf-8")
    if launcher == "launch-muse-lane.ps1":
        assert '[ValidateSet("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")]' in text
    else:
        # claude --help lists low, medium, high, xhigh, max; xhigh/max must not be rejected.
        assert '[ValidateSet("low", "medium", "high", "xhigh", "max")]' in text
        assert '"invalid-level"' not in text
    assert re.search(rf"(?m)^\s*effort\s*=\s*{re.escape(effort_variable)}\s*$", text)
    assert re.search(rf"(?m)^\s*reasoning_effort\s*=\s*{re.escape(effort_variable)}\s*$", text)


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_ignores_native_command_error_startup_noise(tmp_path: Path) -> None:
    rows = _run_session_probe(tmp_path, {"sess-5003-agy-noise": BENIGN_AGY_BLOCK})
    row = rows["sess-5003-agy-noise"]
    assert row["last_line"] == "Status: ready", row["last_line"]
    assert row["error"] == "", row["error"]


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_ignores_deepseek_sdk_unrecognized_model_warning(tmp_path: Path) -> None:
    rows = _run_session_probe(
        tmp_path,
        {"sess-5003-deepseek-warning": ["waiting for next task", SDK_MODEL_WARNING]},
    )
    row = rows["sess-5003-deepseek-warning"]
    assert row["last_line"] == "waiting for next task", row["last_line"]
    assert row["error"] == "", row["error"]


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_benign_only_log_reports_empty_last_line_and_error(tmp_path: Path) -> None:
    rows = _run_session_probe(
        tmp_path,
        {"sess-5003-benign-only": [SDK_MODEL_WARNING, *BENIGN_AGY_BLOCK[2:]]},
    )
    row = rows["sess-5003-benign-only"]
    assert row["last_line"] == "", row["last_line"]
    assert row["error"] == "", row["error"]


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_preserves_real_fatal_error_through_sdk_noise(tmp_path: Path) -> None:
    rows = _run_session_probe(
        tmp_path,
        {
            "sess-5003-fatal": [
                "working",
                "ActionRequiredError: tool approval required",
                SDK_MODEL_WARNING,
            ]
        },
    )
    row = rows["sess-5003-fatal"]
    assert row["error"] == "ActionRequiredError", row["error"]
    assert row["last_line"].startswith("ActionRequiredError"), row["last_line"]


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_preserves_agy_failure_with_exit_context(tmp_path: Path) -> None:
    failure = "agy.exe : fatal: startup failed (exit code 1)"
    rows = _run_session_probe(tmp_path, {"sess-5003-agy-failure": ["working", failure]})
    row = rows["sess-5003-agy-failure"]
    assert row["last_line"] == failure, row["last_line"]
    assert row["error"] != "", "a fatal agy failure must still be reported as an error"


@needs_pwsh
@pytest.mark.unit
def test_session_inventory_reports_ollama_cloud_provider(tmp_path: Path) -> None:
    """#5027: the launcher's state.json provider must surface verbatim, not as a skipped lane."""
    sid = "ollama-cloud-cli-node-a-20261208-114613-4ee6"
    rows = _run_session_probe(tmp_path, {sid: ["waiting for next task"]}, provider="ollama-cloud")
    row = rows[sid]
    assert row["provider"] == "ollama-cloud"
    assert row["error"] == "", row["error"]
