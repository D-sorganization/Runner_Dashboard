"""#5027: permanent version-controlled Ollama Cloud CLI launcher.

The live shared script (OpenBot/Shared/launch-ollama-cloud-lane.ps1) proved the
Ollama Cloud transport: qwen.cmd in OpenAI-compatible mode with
``OPENAI_BASE_URL=https://ollama.com/v1`` billed to ``OLLAMA_API_KEY``. These
tests pin its permanent Runner_Dashboard copy so fleet hosts receive it through
the standard deployment sync, and cover the two integration contracts the issue
calls out: secret redaction via ``rd_session_redact.ps1`` and the ``state.json``
record read by the fleet CLI session inventory.

The generic launcher contracts (terse output, host tag from the environment, no
private topology) are enforced for this file through ``ALL_LAUNCHERS`` in
``test_terse_cli_launchers.py``.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"
LAUNCHER = LAUNCHERS_DIR / "launch-ollama-cloud-lane.ps1"
REDACT_SCRIPT = "C:\\Users\\diete\\.agents\\rd-session\\rd_session_redact.ps1"

POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")


def _text() -> str:
    assert LAUNCHER.is_file(), f"{LAUNCHER} must be version-controlled (#5027)"
    return LAUNCHER.read_text(encoding="utf-8")


def _line_containing(text: str, needle: str) -> str:
    matches = [line for line in text.splitlines() if needle in line]
    assert matches, f"no launcher line contains {needle!r}"
    return matches[0]


def test_launcher_self_identifies_in_its_doc_header() -> None:
    """Anti-phantom Rule 3 matches issue-body paths against PR files; the header must name this file."""
    header = _text().splitlines()[1]
    assert (
        LAUNCHER.name in header
    ), f"doc header must self-identify as {LAUNCHER.name}, got: {header!r}"


def test_launcher_routes_qwen_openai_transport_to_ollama_cloud() -> None:
    text = _text()
    assert (
        "$env:OPENAI_BASE_URL = 'https://ollama.com/v1'" in text
    ), "Ollama Cloud is reached over its OpenAI-compatible endpoint"
    assert (
        "--auth-type openai" in text
    ), "the qwen CLI must run in OpenAI-compatible auth mode"
    assert "--model '$Model'" in text
    assert "qwen.cmd" in text


def test_launcher_reads_ollama_key_from_env_or_vault_and_never_echoes_it() -> None:
    text = _text()
    assert "$env:OLLAMA_API_KEY" in text, "the key comes from the environment first"
    assert (
        "OpenBot\\agent-api-keys\\.vault" in text
    ), "the launcher must fall back to the key vault"
    assert (
        "OLLAMA_API_KEY_MISSING" in text and "exit 5" in text
    ), "a missing key must fail closed with a visible marker"
    assert (
        "$($ollamaKey)" not in text
    ), "the key value must never be interpolated into a written string"
    assert not re.search(
        r"['\"]\s*\+\s*\$ollamaKey", text
    ), "the key value must never be concatenated into a written string"


def test_launcher_state_record_carries_no_secret_fields() -> None:
    text = _text()
    meta = text[
        text.index("$meta = [ordered]@{") : text.index(
            "}", text.index("$meta = [ordered]@{")
        )
    ]
    assert (
        "key" not in meta.lower()
    ), f"state/meta must never record the credential: {meta!r}"


def test_launcher_redacts_cli_output_and_exception_text() -> None:
    text = _text()
    assert REDACT_SCRIPT in text
    assert (
        ". '$RedactScript'" in text
    ), "the runner must dot-source the redactor before logging"
    invoke = _line_containing(text, "qwenExe' --auth-type openai")
    assert (
        "Protect-RdSecrets ([string]" in invoke
    ), "CLI stream output must pass through the redactor before Out-File"
    assert "Out-File -LiteralPath '$logFile'" in invoke
    exception = _line_containing(text, "RD_SESSION_EXCEPTION")
    assert "Protect-RdSecrets" in exception, "exception text can carry a key too"


def test_launcher_writes_inventory_compatible_state() -> None:
    text = _text()
    assert (
        "provider = 'ollama-cloud'" in text
    ), "session inventory reports state.json provider verbatim"
    for field in (
        "session_id",
        "host",
        "provider",
        "model",
        "pid",
        "pid_created_at",
        "status",
        "started_at",
        "lane",
        "work_dir",
    ):
        assert re.search(
            rf"^\s*{field}\s*=", text, re.MULTILINE
        ), f"state.json field {field!r} missing"
    assert "'state.json'" in text and "'meta.json'" in text
    assert (
        "-RdSessionId" in text
    ), "the runner argv must keep the session id discoverable by the inventory probe"


def test_launcher_uses_classifier_guarded_approval_mode() -> None:
    """#5098 supersedes #4967 here: --yolo restored for the unattended Ollama
    lane, while the excluded persistent / cross-session tools still apply."""
    text = _text()
    assert '[string]$ApprovalMode = "yolo"' in text
    # #5140 review: --yolo only when -ApprovalMode yolo; other modes reach the CLI.
    assert "$ApprovalMode -eq 'yolo'" in text
    assert "--approval-mode '$ApprovalMode'" in text
    assert "$approvalFlag --exclude-tools 'cron_create,loop_wakeup,send_message'" in text
    assert "--exclude-tools 'cron_create,loop_wakeup,send_message'" in text


def test_launcher_verifies_fleet_app_identity_before_running() -> None:
    text = _text()
    assert (
        "IDENTITY_PREFLIGHT_FAILED" in text
    ), "a personal gh login must abort the lane before any work"
    assert "Resource not accessible by integration" in text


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


def test_launcher_defaults_to_cheaper_model_and_blocks_expensive_models() -> None:
    text = _text()
    assert '[string]$Model = "mimo-v2.6-flash"' in text
    assert "'kimi-k2.7-code'" in text and "'mimo-v2.6-pro'" in text
    assert "BLOCKED:" in text
    assert "CAP_REACHED:" in text and "$activeOllama.Count -ge 2" in text
