"""Cross-host provider-launch contract (#4783, OpenHarness panel th_89213672e583).

Two launch boundaries exist on purpose and must stay distinct:

* Runner_Dashboard staff runs (``backend/staff/adapters.py``): a declared tool
  allow/deny list plus ``--permission-mode dontAsk`` — nothing unlisted runs.
* Repository_Management lane sessions (``scripts/rd_session.ps1``): an explicit
  ``--dangerously-skip-permissions`` gated by a ``gh api user`` HTTP 403 identity
  preflight, because the lane host has no per-tool policy to render.

These tests are host-independent: they lock the executable *name* (never a path),
the permission flags each CLI needs, and the model-plan rejections, so a node that
has none of the CLIs installed still proves the same contract, and a node that
carries the sibling RM checkout also proves the other half.
"""

from __future__ import annotations

import dataclasses
import shutil
from pathlib import Path

import pytest
from agent_remediation.provider_registry import _ANTIGRAVITY_MODELS, _CURSOR_AGENT_MODELS, _QWEN_MODELS
from staff.adapter_policies import (
    PERMISSION_BYPASS_FLAGS,
    PERMISSION_GATE_FLAGS,
    READ_ONLY_RUN_PROVIDERS,
    unattended_argv_bypass_flags,
)
from staff.adapters import ADAPTERS
from staff.provider_spec import staff_provider_specs

from staff import adapters as adapters_mod

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_RM_SESSION_SCRIPTS = [
    parent / "Repository_Management" / "scripts" / "rd_session.ps1"
    for parent in (_REPO_ROOT.parent, _REPO_ROOT.parent.parent)
]

# The executable each provider's CLI ships under, on every host. A node installs
# it as ``claude.cmd`` or ``/usr/local/bin/claude``; the recipe names only the
# command so PATH decides which build runs.
EXPECTED_EXECUTABLES: dict[str, str] = {
    "claude": "claude",
    "anthropic-api": "claude",
    "claude-ollama": "claude",
    "deepseek-api": "claude",
    "codex": "codex",
    "ollama": "codex",
    "qwen": "qwen",
    "cursor-agent": "cursor-agent",
    "antigravity": "agy",
    "gemini": "gemini",
    "grok": "grok",
}

# Flag -> accepted value(s). A tuple means the value is host-dependent and every
# listed value is safe; the point is that the flag is present and never weakened.
LAUNCH_CONTRACT: dict[str, dict[str, str | tuple[str, ...]]] = {
    "claude": {
        "--permission-mode": "dontAsk",
        "--permission-prompts": "none",
        "--output-format": "stream-json",
    },
    "codex": {
        "--sandbox": "workspace-write",
        "--json": None,
    },
    "qwen": {
        # Locked as shipped. ``docs/agents/qwen-cli.md`` documents ``auto-edit`` for
        # unattended Qwen runs, so this row is wider than that doc; narrowing it is a
        # dispatch-behaviour change for the Qwen lane, not a test concern (#4783 note).
        "--approval-mode": "yolo",
        "--auth-type": "openai",
        "--channel": "CI",
        "--output-format": "stream-json",
    },
    "cursor-agent": {
        # Cursor's OS sandbox is unavailable on Windows, so the host picks the
        # value; neither branch may degrade into a bypass.
        "--sandbox": ("enabled", "disabled"),
        "--output-format": "stream-json",
    },
    "antigravity": {
        "--mode": "auto",
        "--output-format": "stream-json",
    },
}

# Flags that only belong to the lane-session boundary (#1586). None of RD's
# adapter argvs may carry them; the carve-out for Qwen's ``--approval-mode yolo``
# value is tested separately below.
HOST_LAUNCHER_ONLY_FLAGS = frozenset(
    {
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--dangerously-bypass-approvals-and-sandbox",
        "bypassPermissions",
        "danger-full-access",
        "--force",
    }
)


def _value_after(argv: list[str], flag: str) -> str | None:
    return argv[argv.index(flag) + 1] if flag in argv else None


def _recipe(provider_id: str, **kwargs: object) -> list[str]:
    return ADAPTERS[provider_id].build_command("do it", "/tmp/wt", model="m", gitdir="/repo/.git", **kwargs)


# ── executable resolution ───────────────────────────────────────────────────


@pytest.mark.parametrize("provider_id", sorted(EXPECTED_EXECUTABLES))
def test_executable_is_locked_in_the_launch_contract(provider_id: str) -> None:
    assert ADAPTERS[provider_id].executable == EXPECTED_EXECUTABLES[provider_id]
    # RM ingests this row to configure its own launcher; a drift here reaches both hosts.
    assert staff_provider_specs()[provider_id].executable == EXPECTED_EXECUTABLES[provider_id]


@pytest.mark.parametrize("provider_id", sorted(EXPECTED_EXECUTABLES))
def test_executable_is_a_bare_command_name_on_every_host(provider_id: str) -> None:
    """A recipe that embeds a path or a Windows suffix resolves on one host only."""
    executable = ADAPTERS[provider_id].executable
    assert executable
    assert not Path(executable).is_absolute()
    assert "/" not in executable and "\\" not in executable
    assert not executable.lower().endswith((".exe", ".cmd", ".bat", ".ps1", ".sh"))
    assert executable == Path(executable).name and " " not in executable


@pytest.mark.parametrize(
    ("alias", "provider_id"),
    [("claude-code", "claude"), ("codex-cli", "codex"), ("agy", "antigravity"), ("qwen-code", "qwen")],
)
def test_historical_alias_spellings_resolve_to_the_same_recipe(alias: str, provider_id: str) -> None:
    assert adapters_mod.get_adapter(alias) is ADAPTERS[provider_id]


def test_path_probe_receives_the_bare_executable_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """``installed()`` asks PATH for the command name, never a host-specific path."""
    probed: list[str] = []

    def fake_which(cmd: str, *_args: object, **_kwargs: object) -> None:
        probed.append(str(cmd))
        return None

    monkeypatch.setattr(shutil, "which", fake_which)
    probeless = {pid for pid, adapter in ADAPTERS.items() if adapter.installed_override}
    for provider_id, adapter in ADAPTERS.items():
        if provider_id not in probeless:
            assert adapter.installed() is False, provider_id
    assert set(probed) == {ADAPTERS[pid].executable for pid, ad in ADAPTERS.items() if pid not in probeless}


def test_credential_gated_providers_declare_an_install_override() -> None:
    """A provider that bills an API plan must not look installed from PATH alone.

    The seat CLIs resolve through PATH, so ``installed()`` is enough for them.
    ``anthropic-api`` needs a key, ``deepseek-api`` a host opt-in (#4231),
    ``qwen`` a Token Plan key, and ``subq`` a prepaid SubQ balance, so each
    declares a probe instead.
    """
    overrides = {pid for pid, adapter in ADAPTERS.items() if adapter.installed_override}
    assert overrides == {"anthropic-api", "deepseek-api", "qwen", "subq"}
    assert ADAPTERS["qwen"].installed_override is adapters_mod.qwen_available
    assert ADAPTERS["subq"].installed_override is adapters_mod.subq_available


# ── expected CLI flags ──────────────────────────────────────────────────────


@pytest.mark.parametrize("provider_id", sorted(LAUNCH_CONTRACT))
def test_unattended_argv_carries_the_locked_flags(provider_id: str) -> None:
    argv = _recipe(provider_id)
    assert argv[0] == ADAPTERS[provider_id].executable
    for flag, expected in LAUNCH_CONTRACT[provider_id].items():
        assert flag in argv, f"{provider_id}: {flag} dropped from {argv}"
        if expected is None:
            continue
        actual = _value_after(argv, flag)
        accepted = (expected,) if isinstance(expected, str) else expected
        assert actual in accepted, f"{provider_id}: {flag} -> {actual!r}, accepted {accepted}"


@pytest.mark.parametrize("provider_id", sorted(LAUNCH_CONTRACT))
def test_exported_headless_flags_name_the_permission_flag(provider_id: str) -> None:
    headless = set(staff_provider_specs()[provider_id].headless_flags)
    assert set(PERMISSION_GATE_FLAGS) & headless


@pytest.mark.parametrize("provider_id", sorted(EXPECTED_EXECUTABLES))
def test_no_unattended_recipe_embeds_a_host_launcher_flag(provider_id: str) -> None:
    embedded = HOST_LAUNCHER_ONLY_FLAGS & set(ADAPTERS[provider_id].argv)
    assert not embedded, f"{provider_id} argv template embeds {sorted(embedded)}"


@pytest.mark.parametrize("provider_id", sorted(ADAPTERS))
def test_build_and_chat_command_never_adopt_the_lane_session_bypass(provider_id: str) -> None:
    adapter = ADAPTERS[provider_id]
    commands = [adapter.build_command("do it", "/tmp/wt", model="m")]
    try:
        commands.append(adapter.chat_argv("hi", "/tmp/wt"))
    except adapters_mod.ChatReadOnlyUnsupportedError:
        pass
    if adapter.unattended and provider_id in READ_ONLY_RUN_PROVIDERS:
        commands.append(adapter.build_command("inspect", "/tmp/wt", read_only=True))
    for argv in commands:
        assert not HOST_LAUNCHER_ONLY_FLAGS & set(argv), argv


@pytest.mark.parametrize("provider_id", sorted(LAUNCH_CONTRACT))
def test_read_only_and_resume_paths_keep_the_permission_flag(provider_id: str) -> None:
    """Resuming a session or tightening to read-only may not drop the gate."""
    gate = ADAPTERS[provider_id].permission_gate_flag
    assert gate is not None, provider_id
    plain = _recipe(provider_id)
    resumed = _recipe(provider_id, session_id="sess-1")
    assert _value_after(resumed, gate) == _value_after(plain, gate)
    assert not unattended_argv_bypass_flags(provider_id, resumed), resumed


@pytest.mark.parametrize("provider_id", sorted(ADAPTERS))
def test_every_adapter_declares_its_permission_gate(provider_id: str) -> None:
    """The gate each launch needs is declared by the adapter, not guessed from argv."""
    adapter = ADAPTERS[provider_id]
    gate = adapter.permission_gate_flag
    assert gate in PERMISSION_GATE_FLAGS
    assert gate in adapter.argv
    argv = adapter.build_command("do it", "/tmp/wt", model="m")
    assert gate in argv, f"{provider_id}: rendered launch argv lost {gate}"
    resumed = adapter.build_command("do it", "/tmp/wt", model="m", session_id="sess-1")
    assert gate in resumed, f"{provider_id}: resume argv lost {gate}"
    if provider_id in READ_ONLY_RUN_PROVIDERS:
        read_only = adapter.build_command("inspect", "/tmp/wt", model="m", read_only=True)
        assert gate in read_only, f"{provider_id}: read-only argv lost {gate}"


def test_build_command_refuses_an_argv_that_lost_its_permission_gate() -> None:
    """An empty ``{policy}`` slot drops the flag that precedes it — the gate must not go.

    That drop is how a template edit could silently remove the permission gate;
    the build_command postcondition has to fail there instead of leaving a node
    with an interactive CLI prompt (#4783).
    """
    gateless = dataclasses.replace(
        ADAPTERS["gemini"],
        argv=("-p", "{prompt}", "--approval-mode", "{policy}", "--model", "m"),
    )
    with pytest.raises(AssertionError, match="permission gate"):
        gateless.build_command("do it", "/tmp/wt")


# ── the qwen bypass carve-out stays narrow ─────────────────────────────────


def test_yolo_carve_out_only_excuses_the_approval_mode_value() -> None:
    """Qwen names headless edits ``--approval-mode yolo``; its separate ``--yolo`` is a bypass.

    The #1586 guard excuses the value, not the flag: an unconditional carve-out
    would blind the guard for exactly the provider that has a real ``--yolo``.
    """
    assert not unattended_argv_bypass_flags("qwen", ["qwen", "--approval-mode", "yolo"])
    assert unattended_argv_bypass_flags("qwen", ["qwen", "--yolo"]), "bare --yolo must stay a bypass"
    assert unattended_argv_bypass_flags("qwen", ["qwen", "yolo"]), "yolo outside its flag slot is a bypass"
    assert unattended_argv_bypass_flags("claude", ["claude", "--approval-mode", "yolo"])


def test_build_command_refuses_a_bypass_in_a_qwen_recipe() -> None:
    bypassing = dataclasses.replace(ADAPTERS["qwen"], argv=("--yolo", "--model", "{model}", "{prompt}"))
    with pytest.raises(AssertionError):
        bypassing.build_command("do it", "/tmp/wt", model="qwen3.8-flash")


def test_known_bypass_flags_stay_listed() -> None:
    assert "--dangerously-skip-permissions" in PERMISSION_BYPASS_FLAGS
    assert "--yolo" in PERMISSION_BYPASS_FLAGS


# ── banned / out-of-plan model rejection ───────────────────────────────────


@pytest.mark.parametrize(
    ("provider_id", "model"),
    [("qwen", "composer-2.5"), ("antigravity", "composer-2.5"), ("qwen", "grok-4.7-high"), ("antigravity", "sonnet")],
)
def test_cursor_or_anthropic_plan_models_are_rejected_elsewhere(provider_id: str, model: str) -> None:
    with pytest.raises(ValueError, match="unknown model"):
        ADAPTERS[provider_id].build_command("do it", "/tmp/wt", model=model)


@pytest.mark.parametrize("model", ["gpt-5", "claude-sonnet-4", "grok-code-fast-1", "composer-9"])
def test_out_of_plan_cursor_models_are_rejected(model: str) -> None:
    with pytest.raises(ValueError, match="unknown model"):
        ADAPTERS["cursor-agent"].build_command("do it", "/tmp/wt", model=model)


@pytest.mark.parametrize(
    ("provider_id", "plan"),
    [("qwen", _QWEN_MODELS), ("cursor-agent", _CURSOR_AGENT_MODELS), ("antigravity", _ANTIGRAVITY_MODELS)],
)
def test_adapter_plan_list_matches_the_registry_plan(provider_id: str, plan: tuple[str, ...]) -> None:
    """A provider may launch exactly the models its own subscription plan lists."""
    assert ADAPTERS[provider_id].models == plan


@pytest.mark.parametrize("provider_id", sorted(ADAPTERS))
def test_declared_defaults_are_launchable_on_their_own_provider(provider_id: str) -> None:
    """No tier/default table may hand a provider a model its own plan bans."""
    ADAPTERS[provider_id].build_command("do it", "/tmp/wt")


# ── the sibling boundary (skipped where no RM checkout sits beside RD) ──────


def _rm_session_script() -> Path:
    path = next((p for p in _RM_SESSION_SCRIPTS if p.is_file()), None)
    if path is None:
        pytest.skip("no Repository_Management checkout beside this repository")
    return path


def test_lane_session_boundary_keeps_its_403_preflight() -> None:
    text = _rm_session_script().read_text(encoding="utf-8")
    assert "gh api user" in text
    assert "403|Resource not accessible by integration" in text
    assert "IDENTITY_PREFLIGHT_FAILED" in text
    assert "--dangerously-skip-permissions" in text


def test_the_two_boundaries_stay_distinct() -> None:
    """RD gates per tool; the lane host gates by identity. Neither borrows the other's mechanism."""
    text = _rm_session_script().read_text(encoding="utf-8")
    assert "dontAsk" not in text and "--allowedTools" not in text
    assert _value_after(ADAPTERS["claude"].build_command("x", "/w"), "--permission-mode") == "dontAsk"
    assert "--dangerously-skip-permissions" not in ADAPTERS["claude"].argv
