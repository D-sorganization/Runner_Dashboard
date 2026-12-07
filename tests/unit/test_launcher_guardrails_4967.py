"""#4967: Qwen permission guardrails, Model commit trailers, retired sonnet-4-6 defaults."""

from __future__ import annotations

from pathlib import Path

LAUNCHERS_DIR = Path(__file__).resolve().parents[2] / "scripts" / "launchers"

RULES_LAUNCHERS = (
    "launch-qwen-lane.ps1",
    "launch-claude-sub-lane.ps1",
    "launch-claude-api-lane.ps1",
)
CURRENT_SONNET = "claude-sonnet-5-5"
BANNED_LANE_TOOLS = "cron_create,loop_wakeup,send_message"


def _read(name: str) -> str:
    return (LAUNCHERS_DIR / name).read_text(encoding="utf-8")


def test_qwen_launcher_uses_configurable_approval_mode_instead_of_bare_yolo() -> None:
    """Bare --yolo auto-approves risky actions; the launcher must gate on an explicit approval mode."""
    text = _read("launch-qwen-lane.ps1")
    assert '[string]$ApprovalMode = "auto"' in text, "Qwen launcher must default to the classifier-guarded auto mode"
    assert "--approval-mode '$ApprovalMode'" in text, "launcher must pass the configured approval mode to qwen"
    assert "--yolo" not in text, "bare --yolo bypasses every permission guardrail"


def test_qwen_launcher_excludes_persistent_and_cross_session_tools() -> None:
    """One-shot lanes must not schedule follow-up work or message other sessions, even under yolo."""
    text = _read("launch-qwen-lane.ps1")
    assert f"--exclude-tools '{BANNED_LANE_TOOLS}'" in text


def test_qwen_launcher_records_approval_mode_in_session_meta() -> None:
    """The guardrail the lane actually ran with must be visible in the session record."""
    text = _read("launch-qwen-lane.ps1")
    assert "approval_mode = $ApprovalMode" in text


def test_rules_launchers_require_model_and_agent_id_commit_trailers() -> None:
    """RD exact-head review binds the author model from commit trailers, so launchers must order them."""
    for name in RULES_LAUNCHERS:
        text = _read(name)
        assert "Model: $Model" in text, f"{name} must order a Model commit trailer"
        provider = "qwen" if "qwen" in name else "claude"
        assert f"Agent-Id: {provider}" in text, f"{name} must order an Agent-Id commit trailer"


def test_claude_launchers_retire_stale_sonnet_4_6_default() -> None:
    for name in ("launch-claude-sub-lane.ps1", "launch-claude-api-lane.ps1"):
        text = _read(name)
        assert "claude-sonnet-4-6" not in text, f"{name} still ships a stale sonnet-4-6 reference"
        assert f'[string]$Model = "{CURRENT_SONNET}"' in text, f"{name} must default to {CURRENT_SONNET}"


def test_lane_prompts_seed_claude_lanes_on_current_sonnet() -> None:
    from coordination import lane_prompts

    models = {a["lane_id"]: a["subagent_model"] for a in lane_prompts.DEFAULT_LANE_ASSIGNMENTS}
    seeded = sorted(lane for lane in models if lane.startswith("claude-"))
    assert seeded == ["claude-desk-2", "claude-desk-3", "claude-desk-4", "claude-oglaptop-2"]
    assert all(models[lane] == CURRENT_SONNET for lane in seeded), models
    assert "claude-sonnet-4-6" not in models.values()
