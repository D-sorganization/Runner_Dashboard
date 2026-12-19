"""TDD tests for per-host GPU load and count-only manual CLI session probes (#5167)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

import host_metrics_cache  # noqa: E402


def test_parse_windows_gpu_prefers_nvidia_smi_and_ignores_integrated_counter() -> None:
    raw = {
        "gpu_source": "nvidia-smi",
        "gpu_name": "NVIDIA GeForce RTX 5070 Laptop GPU",
        "gpu_util_percent": 14.0,
        "gpu_vram_used_mb": 1024.0,
        "gpu_vram_total_mb": 8192.0,
    }
    parsed = host_metrics_cache._parse_windows_gpu_block(raw)
    assert parsed is not None
    assert parsed["status"] == "ok"
    assert parsed["source"] == "nvidia-smi"
    assert parsed["count"] == 1
    gpu0 = parsed["gpus"][0]
    assert gpu0["name"] == "NVIDIA GeForce RTX 5070 Laptop GPU"
    assert gpu0["utilization_percent"] == pytest.approx(14.0)
    assert gpu0["gpu_util_percent"] == pytest.approx(14.0)
    assert gpu0["vram_percent"] == pytest.approx(12.5)
    assert gpu0["kind"] == "discrete"


def test_parse_windows_gpu_falls_back_to_gpu_engine_counter_for_non_nvidia() -> None:
    raw = {
        "gpu_source": "windows-gpu-counter",
        "gpu_name": "Intel(R) Iris(R) Xe Graphics",
        "gpu_util_percent": 7.4,
    }
    parsed = host_metrics_cache._parse_windows_gpu_block(raw)
    assert parsed is not None
    assert parsed["status"] == "ok"
    assert parsed["source"] == "windows-gpu-counter"
    assert parsed["count"] == 1
    gpu0 = parsed["gpus"][0]
    assert gpu0["name"] == "Intel(R) Iris(R) Xe Graphics"
    assert gpu0["utilization_percent"] == pytest.approx(7.4)
    assert gpu0["kind"] == "integrated"


def test_parse_windows_gpu_returns_none_when_unread_never_false_zero() -> None:
    assert host_metrics_cache._parse_windows_gpu_block({}) is None
    assert host_metrics_cache._parse_windows_gpu_block({"gpu_source": "none"}) is None
    assert (
        host_metrics_cache._parse_windows_gpu_block({"gpu_source": "windows-gpu-counter", "gpu_util_percent": None})
        is None
    )


def test_detect_linux_drm_gpu_status_distinguishes_integrated_only_from_none(tmp_path: Path) -> None:
    drm = tmp_path / "drm"
    card0 = drm / "card0" / "device"
    card0.mkdir(parents=True)
    (card0 / "vendor").write_text("0x8086\n", encoding="utf-8")

    integrated = host_metrics_cache.detect_linux_drm_gpu_status(drm_root=drm)
    assert integrated is not None
    assert integrated["status"] == "integrated_only"
    assert integrated["integrated_only"] is True
    assert integrated["gpus"] == []

    empty_drm = tmp_path / "empty_drm"
    empty_drm.mkdir()
    none_res = host_metrics_cache.detect_linux_drm_gpu_status(drm_root=empty_drm)
    assert none_res is not None
    assert none_res["status"] == "none"
    assert none_res["gpus"] == []


def test_count_manual_cli_sessions_deduplicates_children_and_excludes_fleet_and_openbot() -> None:
    procs = [
        # Hand-opened claude in Windows Terminal + child claude process -> counts as 1
        {"pid": 100, "ppid": 1, "name": "WindowsTerminal.exe", "cmdline": "WindowsTerminal.exe"},
        {"pid": 101, "ppid": 100, "name": "pwsh.exe", "cmdline": "pwsh.exe"},
        {"pid": 102, "ppid": 101, "name": "node.exe", "cmdline": "node.exe C:\\npm\\claude\\cli.js"},
        {"pid": 103, "ppid": 102, "name": "claude.exe", "cmdline": "claude.exe --subagent"},
        # Hand-opened codex in bash -> counts as 1
        {"pid": 200, "ppid": 1, "name": "bash", "cmdline": "-bash"},
        {"pid": 201, "ppid": 200, "name": "codex", "cmdline": "codex --model gpt-6"},
        # Fleet-managed lane -> MUST be excluded (0)
        {"pid": 300, "ppid": 1, "name": "pwsh.exe", "cmdline": "pwsh -File scripts/lanes/lane-launch.ps1"},
        {"pid": 301, "ppid": 300, "name": "claude.exe", "cmdline": "claude --print"},
        # OpenBot-managed internal agent -> MUST be excluded (0)
        {"pid": 400, "ppid": 1, "name": "OpenBot.exe", "cmdline": "OpenBot.exe"},
        {"pid": 401, "ppid": 400, "name": "antigravity-acp.exe", "cmdline": "antigravity-acp.exe"},
        {"pid": 402, "ppid": 401, "name": "agy.exe", "cmdline": "agy serve"},
        # Unrelated editor/browser -> 0
        {"pid": 500, "ppid": 1, "name": "chrome.exe", "cmdline": "chrome.exe"},
    ]
    assert host_metrics_cache.count_manual_cli_sessions_from_procs(procs) == 2


def test_cli_sessions_and_gpu_from_cache_respect_staleness_and_omit_pii(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache_path = tmp_path / "host_metrics.json"
    monkeypatch.setattr(host_metrics_cache, "cache_file_path", lambda: cache_path)

    fresh_payload = {
        "schema_version": 1,
        "sampled_at": datetime.now(UTC).isoformat(),
        "hostname": "hub-a",
        "windows": {"cpu_percent": 20.0, "memory_percent": 40.0},
        "gpu": {
            "status": "ok",
            "source": "nvidia-smi",
            "count": 1,
            "gpus": [
                {
                    "name": "NVIDIA GeForce RTX 3090",
                    "utilization_percent": 18.0,
                    "gpu_util_percent": 18.0,
                    "vram_percent": 22.0,
                    "kind": "discrete",
                    "source": "nvidia-smi",
                }
            ],
        },
        "cli_sessions": {"manual": 3, "status": "ok", "source": "windows-process-tree"},
    }
    cache_path.write_text(json.dumps(fresh_payload), encoding="utf-8")

    gpu = host_metrics_cache.gpu_from_cache()
    assert gpu is not None
    assert gpu["gpus"][0]["name"] == "NVIDIA GeForce RTX 3090"

    cli = host_metrics_cache.cli_sessions_from_cache()
    assert cli == {"manual": 3, "status": "ok", "source": "windows-process-tree"}
    # Privacy contract: only count/status/source keys
    assert set(cli.keys()) <= {"manual", "status", "source"}

    # Stale cache returns None (never stale count/GPU)
    stale_payload = {**fresh_payload, "sampled_at": (datetime.now(UTC) - timedelta(minutes=10)).isoformat()}
    cache_path.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert host_metrics_cache.gpu_from_cache() is None
    assert host_metrics_cache.cli_sessions_from_cache() is None


def test_windows_host_probe_preserves_cpu_ram_when_gpu_and_cli_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """CPU and memory must survive when GPU or CLI sub-probes fail or time out (#5177)."""
    monkeypatch.setattr(host_metrics_cache, "_expects_windows_host_metrics", lambda: True)
    monkeypatch.setattr(
        host_metrics_cache,
        "_windows_cpu_ram_probe_json",
        lambda: {
            "cpu_percent": 31.5,
            "memory_total_gb": 63.7,
            "memory_used_gb": 42.1,
            "memory_available_gb": 21.6,
            "memory_percent": 66.1,
            "vmmemwsl_working_set_gb": 12.4,
        },
    )
    monkeypatch.setattr(host_metrics_cache, "_windows_gpu_probe_json", lambda: None)
    monkeypatch.setattr(host_metrics_cache, "_windows_cli_probe_json", lambda: None)

    result = host_metrics_cache._windows_host_probe_json()
    assert result is not None
    assert result["cpu_percent"] == pytest.approx(31.5)
    assert result["memory_percent"] == pytest.approx(66.1)
    assert result["vmmemwsl_working_set_gb"] == pytest.approx(12.4)
    assert "gpu" not in result
    assert "manual_cli_sessions" not in result


def test_windows_host_probe_preserves_cpu_ram_and_gpu_when_cli_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """GPU reading survives even when the Windows process-tree CLI probe fails (#5177)."""
    monkeypatch.setattr(host_metrics_cache, "_expects_windows_host_metrics", lambda: True)
    monkeypatch.setattr(
        host_metrics_cache,
        "_windows_cpu_ram_probe_json",
        lambda: {
            "cpu_percent": 22.0,
            "memory_total_gb": 63.7,
            "memory_used_gb": 30.0,
            "memory_available_gb": 33.7,
            "memory_percent": 47.1,
            "vmmemwsl_working_set_gb": 8.0,
        },
    )
    monkeypatch.setattr(
        host_metrics_cache,
        "_windows_gpu_probe_json",
        lambda: {
            "gpu_source": "windows-gpu-counter",
            "gpu_name": "Intel(R) Iris(R) Xe Graphics",
            "gpu_util_percent": 5.2,
        },
    )
    monkeypatch.setattr(host_metrics_cache, "_windows_cli_probe_json", lambda: None)

    result = host_metrics_cache._windows_host_probe_json()
    assert result is not None
    assert result["cpu_percent"] == pytest.approx(22.0)
    assert result["gpu"]["status"] == "ok"
    assert result["gpu"]["gpus"][0]["name"] == "Intel(R) Iris(R) Xe Graphics"
    assert result["gpu"]["gpus"][0]["utilization_percent"] == pytest.approx(5.2)
    assert "manual_cli_sessions" not in result


def test_count_cli_sessions_classifies_subq_lane_as_fleet_not_manual() -> None:
    """Linux subq-lane.sh drain lanes count as automated fleet sessions, never manual (#5177)."""
    procs = [
        # Two subq-lane.sh automated drain lanes -> 2 fleet, 0 manual
        {
            "pid": 2233338,
            "ppid": 1,
            "name": "bash",
            "cmdline": "bash /home/user/subq-lane.sh 16838 claude/branch-a drain",
        },
        {"pid": 2233339, "ppid": 2233338, "name": "bash", "cmdline": "bash runner.sh"},
        {
            "pid": 2233630,
            "ppid": 2233339,
            "name": "node",
            "cmdline": "node /home/user/.npm-global/bin/qwen --yolo -p",
        },
        {
            "pid": 2233479,
            "ppid": 1,
            "name": "bash",
            "cmdline": "bash /home/user/subq-lane.sh 16840 claude/branch-b drain",
        },
        {"pid": 2233480, "ppid": 2233479, "name": "bash", "cmdline": "bash runner.sh"},
        {
            "pid": 2233761,
            "ppid": 2233480,
            "name": "node",
            "cmdline": "node /home/user/.npm-global/bin/qwen --yolo -p",
        },
        # One hand-opened manual claude session -> 1 manual
        {"pid": 3000, "ppid": 1, "name": "bash", "cmdline": "-bash"},
        {"pid": 3001, "ppid": 3000, "name": "claude", "cmdline": "claude"},
        # One OpenBot internal agent -> excluded from both fleet and manual
        {"pid": 4000, "ppid": 1, "name": "OpenBot.exe", "cmdline": "OpenBot.exe"},
        {"pid": 4001, "ppid": 4000, "name": "agy.exe", "cmdline": "agy serve"},
    ]
    counts = host_metrics_cache.count_cli_sessions_from_procs(procs)
    assert counts == {"manual": 1, "fleet": 2}
    assert host_metrics_cache.count_manual_cli_sessions_from_procs(procs) == 1


def test_windows_host_probe_returns_none_when_cpu_ram_probe_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """A raising CPU/RAM sub-probe must degrade to None, not crash the whole sample (#5177 hardening)."""

    def _boom() -> None:
        raise RuntimeError("powershell unavailable")

    monkeypatch.setattr(host_metrics_cache, "_expects_windows_host_metrics", lambda: True)
    monkeypatch.setattr(host_metrics_cache, "_windows_cpu_ram_probe_json", _boom)
    monkeypatch.setattr(host_metrics_cache, "_windows_gpu_probe_json", _boom)
    monkeypatch.setattr(host_metrics_cache, "_windows_cli_probe_json", _boom)

    assert host_metrics_cache._windows_host_probe_json() is None


def test_windows_host_probe_preserves_cpu_ram_when_gpu_and_cli_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """Raising (not just None-returning) GPU/CLI probes must not blank CPU/RAM (#5177 hardening)."""

    def _boom() -> None:
        raise RuntimeError("probe timed out")

    monkeypatch.setattr(host_metrics_cache, "_expects_windows_host_metrics", lambda: True)
    monkeypatch.setattr(
        host_metrics_cache,
        "_windows_cpu_ram_probe_json",
        lambda: {
            "cpu_percent": 11.0,
            "memory_total_gb": 63.7,
            "memory_used_gb": 20.0,
            "memory_available_gb": 43.7,
            "memory_percent": 31.4,
            "vmmemwsl_working_set_gb": None,
        },
    )
    monkeypatch.setattr(host_metrics_cache, "_windows_gpu_probe_json", _boom)
    monkeypatch.setattr(host_metrics_cache, "_windows_cli_probe_json", _boom)

    result = host_metrics_cache._windows_host_probe_json()
    assert result is not None
    assert result["cpu_percent"] == pytest.approx(11.0)
    assert result["memory_percent"] == pytest.approx(31.4)
    assert "gpu" not in result
    assert "manual_cli_sessions" not in result


def test_run_windows_powershell_rejects_non_positive_per_call_timeout() -> None:
    """DbC precondition: per_call_timeout must be strictly positive (#5177)."""
    import system_utils  # noqa: PLC0415

    with pytest.raises(ValueError, match="per_call_timeout"):
        system_utils._run_windows_powershell("Write-Output 1", per_call_timeout=0)
