"""#5033: permanent version-controlled Muse Code CLI lane + inventory support.

Pins the ``launch-muse-lane.ps1`` copy of the staged OpenBot launcher
(``muse exec`` headless lane) and its two fleet contracts: secret redaction
via ``rd_session_redact.ps1`` plus the fleet ``gh`` identity preflight, and
the ``state.json`` record (``provider='muse'``, ``muse-cli-*`` session id)
read by ``fleet-cli-session-inventory.ps1``. Also pins the provider-registry
row that makes ``muse`` appear in the dashboard UI and in the per-host
``fleet-cli-inventory.ps1`` probe set (the two sets must not drift).
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest
from agent_remediation.provider_registry import canonical_provider_id

REPO_ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = REPO_ROOT / "scripts" / "launchers" / "launch-muse-lane.ps1"
SESSION_INVENTORY = REPO_ROOT / "scripts" / "fleet-cli-session-inventory.ps1"
CLI_INVENTORY = REPO_ROOT / "scripts" / "fleet-cli-inventory.ps1"
REDACT_SCRIPT = "C:\\Users\\diete\\.agents\\rd-session\\rd_session_redact.ps1"
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

_MUSE_MODELS = {
    "muse-ember-1.0",
    "muse-ember-1.1",
    "muse-spark-1.3",
    "muse-spark-1.3-contributor",
    "muse-wonder-1.0",
}


def _text(path: Path = LAUNCHER) -> str:
    assert path.is_file(), f"{path} must be version-controlled (#5033)"
    return path.read_text(encoding="utf-8")


def _line_containing(text: str, needle: str) -> str:
    matches = [line for line in text.splitlines() if needle in line]
    assert matches, f"no launcher line contains {needle!r}"
    return matches[0]


def test_launcher_self_identifies_in_its_doc_header() -> None:
    header = _text().splitlines()[1]
    assert LAUNCHER.name in header, f"doc header must self-identify as {LAUNCHER.name}, got: {header!r}"


def test_launcher_builds_headless_muse_exec_argv() -> None:
    text = _text()
    for flag in (
        "'exec'",
        "'--json'",
        "'--provider', 'meta'",
        "'--model', '$Model'",
        "'--reasoning-effort', '$ReasoningEffort'",
        "'--workspace', '$WorkDir'",
        "'--prompt-file', '$promptFile'",
        "'--user-input-auto-resolve'",
        "'--trust-workspace'",
        "'--yolo'",
    ):
        assert flag in text, f"muse exec argv fragment {flag!r} missing"
    assert '[string]$Model = "muse-ember-1.1"' in text
    assert '[ValidateSet("none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra")]' in text
    assert '[string]$ReasoningEffort = "medium"' in text
    assert "'--max-model-steps'" in text, "optional model-step cap must stay wired"


def test_launcher_resolves_muse_binary_and_caps_wall_time() -> None:
    text = _text()
    assert "Get-Command muse" in text, "PATH resolution must be tried"
    assert ".local" in text and "provider-runtimes" in text, "fleet install locations must be probed"
    assert "[int]$MaxWallTimeSec = 3600" in text  # #5098: 60m wall cap
    assert "watchdog.ps1" in text and "'-Seconds', '$MaxWallTimeSec'" in text, "the wall-time watchdog must stay wired"
    assert "while ((Get-Date) -lt $deadline)" in text, "watchdog polls to the deadline (#5098 inactivity guard)"
    assert "Name LIKE 'muse%'" in text, "the watchdog must target muse* processes"


def test_watchdog_terminates_the_full_process_tree() -> None:
    """#5098: the wall-time kill must reap child commands, not just muse by name.

    ``Stop-Process`` on muse* processes leaves grandchildren (git, pytest, node
    helpers) alive holding the runner's stdout pipe, so the lane hangs past its
    cap. The watchdog must taskkill the discovered roots with /T /F.
    """
    text = _text()
    kill_line = _line_containing(text, "taskkill.exe /PID")
    assert "/PID" in kill_line and "/T" in kill_line and "/F" in kill_line, (
        f"watchdog must taskkill the root with /T /F: {kill_line!r}"
    )
    assert "ParentProcessId" in text, (
        "root discovery must also cover the runner's direct child (muse.cmd -> cmd.exe -> node)"
    )


def test_launcher_redacts_output_and_verifies_fleet_identity_first() -> None:
    text = _text()
    assert REDACT_SCRIPT in text
    assert ". '$RedactScript'" in text, "the runner must dot-source the redactor before logging"
    invoke = _line_containing(text, "'$museExe' @museArgs")
    assert "Protect-RdSecrets ([string]" in invoke, "CLI stream output must pass through the redactor"
    assert "Resource not accessible by integration" in text
    assert "IDENTITY_PREFLIGHT_FAILED" in text
    assert text.index("IDENTITY_PREFLIGHT_FAILED") < text.index("'$museExe' @museArgs"), (
        "identity preflight must run before the muse lane starts"
    )


def test_launcher_requires_muse_auth_without_recording_secrets() -> None:
    text = _text()
    assert "META_API_KEY" in text, "META_API_KEY auth path must be honoured"
    assert "MUSE_AUTH_MISSING" in text, "no login and no key must fail closed with a visible marker"
    meta = text[text.index("$meta = [ordered]@{") : text.index("}", text.index("$meta = [ordered]@{"))]
    assert "META_API_KEY" not in meta and "api_key" not in meta.lower(), (
        f"state/meta must never record the credential: {meta!r}"
    )


def test_launcher_writes_inventory_compatible_state() -> None:
    text = _text()
    assert "provider = 'muse'" in text, "session inventory reports state.json provider verbatim"
    assert re.search(r'\$sid\s*=\s*"muse-cli-\$Host', text), "session ids must carry the muse-cli-* prefix"
    for field in (
        "session_id",
        "host",
        "provider",
        "model",
        "pid",
        "pid_created_at",
        "started_at",
        "lane",
        "work_dir",
    ):
        assert re.search(rf"^\s*{field}\s*=", text, re.MULTILINE), f"state.json field {field!r} missing"
    assert "'state.json'" in text and "'meta.json'" in text
    assert "-RdSessionId" in text, "the runner argv must keep the session id discoverable by the inventory probe"
    assert "RD_SESSION_EXIT" in text


def test_session_inventory_tracks_muse_processes_and_sessions() -> None:
    text = _text(SESSION_INVENTORY)
    assert "Name LIKE 'muse%'" in text, "the CIM filter must include muse* processes"
    assert "$sid -like 'muse-cli-*'" in text, "muse-cli-* sessions must resolve to provider 'muse'"


def test_cli_inventory_default_set_includes_muse() -> None:
    text = _text(CLI_INVENTORY)
    default = re.search(r"\[string\[\]\]\$Clis\s*=\s*@\(([^)]*)\)", text)
    assert default, "fleet-cli-inventory.ps1 must declare a default CLI set"
    shipped = {name.strip().strip("'\"") for name in default.group(1).split(",")}
    assert "muse" in shipped


def test_provider_registry_registers_muse_cli_for_the_dashboard() -> None:
    # Resolve registry state through the live module namespace: sibling suites
    # (tests/api/test_providers_registry.py) reload agent_remediation.provider_registry,
    # rebinding PROVIDER_REGISTRY and the ProviderEntry class, so a value-imported
    # tuple from a pre-reload epoch never compares equal to a live entry.
    from agent_remediation import provider_registry  # noqa: PLC0415

    entry = provider_registry.by_dashboard_id()["muse_cli"]
    assert entry.conductor_id == "muse-cli"
    assert entry.availability_probe == ("muse",)
    assert _MUSE_MODELS <= set(entry.models), f"registry models missing verified ids: {entry.models!r}"
    assert "muse login" in entry.setup_hint, "setup hint must document the auth prerequisite"
    assert canonical_provider_id("muse") == "muse_cli"
    assert canonical_provider_id("muse-cli") == "muse_cli"
    assert entry in provider_registry.PROVIDER_REGISTRY


@pytest.mark.skipif(POWERSHELL is None, reason="PowerShell not available on this host")
def test_launcher_parses_as_powershell() -> None:
    assert POWERSHELL is not None
    command = (
        "$errors = $null; "
        f"[void][System.Management.Automation.Language.Parser]::ParseFile('{LAUNCHER}', [ref]$null, [ref]$errors); "
        "if ($errors) { $errors | ForEach-Object { Write-Output $_.Message }; exit 1 }"
    )
    done = subprocess.run(
        [POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", command],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_launcher_enforces_muse_ember_and_single_lane_cap() -> None:
    text = _text()
    assert '[string]$Model = "muse-ember-1.1"' in text
    assert "$Model -notmatch '^muse-ember'" in text
    assert "BLOCKED:" in text
    assert "CAP_REACHED:" in text and "$activeMuse.Count -ge 1" in text
