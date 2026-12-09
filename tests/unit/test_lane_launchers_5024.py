"""#5024: AGY WSL sessions must never route ``gh`` through the Windows interop pipe.

The audited hang is a ``gh`` call from inside WSL riding the WSL-to-Windows
interop transport (``powershell.exe -Command "gh ..."`` or ``/mnt/c gh.exe``):
the piped transport never flushes and the lane only dies when the print timeout
expires. #5035/#5046 added the resolved-``gh`` path fence; this contract covers
the remaining escape hatches:

- the session prompt itself must forbid invoking ``powershell.exe``/``cmd.exe``,
  so the agent cannot route around the fence by hand;
- the pre-flight must reject a ``gh`` that is not an absolute executable path
  (a shell function or alias resolves as a bare token), and
- the fleet App identity probe must collect output first and be bounded by
  ``timeout``, so a wrapper hiding an interop transport cannot hang lane start.

The generic launcher contracts stay enforced through ``ALL_LAUNCHERS`` in
``test_terse_cli_launchers.py`` and the #5035 transport fence in
``test_lane_launchers_5035.py``.
"""

from __future__ import annotations

from pathlib import Path

AGY_LAUNCHER = Path(__file__).resolve().parents[2] / "scripts" / "launchers" / "launch-agy-lane.ps1"


def _agy_text() -> str:
    assert AGY_LAUNCHER.is_file(), f"{AGY_LAUNCHER} must be version-controlled"
    return AGY_LAUNCHER.read_text(encoding="utf-8")


def test_agy_prompt_carries_wsl_execution_rule() -> None:
    """The generated prompt must forbid powershell.exe/cmd.exe, not just a comment."""
    text = _agy_text()
    rule_lines = [line for line in text.splitlines() if "WSL EXECUTION RULE:" in line]
    assert rule_lines, "launcher must define a WSL EXECUTION RULE for the session prompt"
    rule = rule_lines[0]
    assert "powershell.exe" in rule, "the rule must name the powershell.exe hang vector"
    assert "cmd.exe" in rule, "the rule must also forbid cmd.exe"
    prompt_writes = [line for line in text.splitlines() if "WriteAllText($PromptFile" in line]
    assert prompt_writes, "launcher must write the prompt file"
    assert "$wslRule" in prompt_writes[0], "the WSL rule must be part of the written prompt"


def test_agy_preflight_rejects_gh_that_is_not_an_executable_path() -> None:
    """command -v can return a function/alias token; only an absolute executable may pass."""
    text = _agy_text()
    assert "non_path_gh" in text, "a bare command -v token (function/alias) must fail with a named reason"
    assert "gh_not_executable" in text, "a non-executable path must fail with a named reason"
    assert any("-x" in line and "GH_BIN" in line for line in text.splitlines()), (
        "the preflight must require the resolved gh path to be executable"
    )


def test_agy_identity_probe_is_bounded_and_pipefail_safe() -> None:
    """Probe gh api user into a variable first; never an unbounded gh | grep -q pipe."""
    text = _agy_text()
    lines = text.splitlines()
    probe_lines = [line for line in lines if "gh api user" in line]
    assert probe_lines, "the pre-flight must prove the fleet App identity"
    assert any("timeout" in line for line in probe_lines), (
        "the identity probe must be bounded by timeout so an interop wrapper cannot hang"
    )
    assert any("ID_OUT=" in line for line in lines), "probe output must be captured before matching"
    assert not any("gh api user" in line and "grep -q" in line for line in lines), (
        "piping gh output into grep -q is not pipefail-safe"
    )
    assert "GH_IDENTITY_PREFLIGHT_FAILED" in text, "identity failure must be named in the log"


def test_agy_identity_probe_runs_before_agy_invocation() -> None:
    text = _agy_text()
    assert text.index("GH_IDENTITY_PREFLIGHT_FAILED") < text.index("agy --print"), (
        "the identity pre-flight must run before agy starts"
    )
