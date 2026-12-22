"""Cached low-overhead host metrics (#4309).

A background ``host-metrics-probe`` samples about every 30 s and atomically writes
``host_metrics.json`` under ``RUNNER_DASHBOARD_STATE_DIR``. Dashboard, fleet
status, and ``runner-scheduler`` read that file only — they never fork
``powershell.exe`` on the request or scheduler tick path.

Missing or stale cache is reported as ``unknown``; consumers must not treat WSL
psutil figures as a healthy Windows host.
"""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from dashboard_config import HOSTNAME, RUNNER_BASE_DIR
from host_metrics import normalize_host_key

logger = logging.getLogger(__name__)

CACHE_SCHEMA_VERSION = 1
CACHE_BASENAME = "host_metrics.json"
DEFAULT_SAMPLE_INTERVAL_S = 30.0
DEFAULT_STALE_AFTER_S = float(os.environ.get("RUNNER_HOST_METRICS_STALE_S", "90"))

CacheStatus = Literal["fresh", "stale", "missing"]


def state_dir() -> Path:
    """Return the dashboard state directory shared by the host metric files."""
    override = os.environ.get("RUNNER_DASHBOARD_STATE_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".config" / "runner-dashboard"


def cache_file_path() -> Path:
    """Return the canonical host-metrics cache path for this node."""
    return state_dir() / CACHE_BASENAME


def dashboard_service_present() -> bool:
    """Return True when a runner-dashboard systemd unit is enabled on this host."""
    if shutil.which("systemctl") is None:
        return False
    probes = (
        ["systemctl", "is-enabled", "runner-dashboard.service"],
        ["systemctl", "--user", "is-enabled", "runner-dashboard.service"],
    )
    for cmd in probes:
        try:
            completed = subprocess.run(cmd, capture_output=True, timeout=2, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if completed.returncode == 0:
            return True
    return False


def warn_host_metrics_cache_at_startup() -> None:
    """Log once at process start when the cache is missing/stale (#4443)."""
    if not dashboard_service_present():
        return
    result = read_cache()
    if result.status == "fresh":
        return
    logger.warning(
        "host_metrics cache %s at %s — fleet status may show host offline until "
        "runner-dashboard-host-metrics-probe.timer is installed (bash deploy/install-host-metrics-probe.sh; "
        "system scope needs sudo)",
        result.status,
        result.path,
    )


def _parse_sampled_at(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _cache_age_seconds(sampled_at: datetime) -> float:
    return max(0.0, (datetime.now(UTC) - sampled_at).total_seconds())


@dataclass(frozen=True)
class CacheReadResult:
    status: CacheStatus
    payload: dict[str, Any] | None
    age_seconds: float | None
    path: Path

    @property
    def is_usable(self) -> bool:
        return self.status == "fresh" and isinstance(self.payload, dict)


def read_cache(*, stale_after_s: float = DEFAULT_STALE_AFTER_S) -> CacheReadResult:
    """Load the on-disk host metrics cache and classify freshness."""
    path = cache_file_path()
    if not path.is_file():
        return CacheReadResult(status="missing", payload=None, age_seconds=None, path=path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("host_metrics cache unreadable: %s", exc)
        return CacheReadResult(status="missing", payload=None, age_seconds=None, path=path)
    if not isinstance(payload, dict):
        return CacheReadResult(status="missing", payload=None, age_seconds=None, path=path)
    sampled_at = _parse_sampled_at(payload.get("sampled_at"))
    if sampled_at is None:
        return CacheReadResult(status="stale", payload=payload, age_seconds=None, path=path)
    age = _cache_age_seconds(sampled_at)
    if age > stale_after_s:
        return CacheReadResult(status="stale", payload=payload, age_seconds=age, path=path)
    return CacheReadResult(status="fresh", payload=payload, age_seconds=age, path=path)


def write_cache_atomic(payload: dict[str, Any], *, path: Path | None = None) -> Path:
    """Persist ``payload`` with a tmp+rename write (probe-only)."""
    target = path or cache_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target


def _read_proc_mem_available_gb(proc_root: Path | None = None) -> float | None:
    root = proc_root or Path("/proc")
    try:
        for line in (root / "meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) / (1024 * 1024)
    except (OSError, ValueError, IndexError):
        return None
    return None


def _read_proc_wsl_memory_used_gb(proc_root: Path | None = None) -> float | None:
    root = proc_root or Path("/proc")
    try:
        mem_total_kb = None
        mem_available_kb = None
        for line in (root / "meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                mem_total_kb = int(line.split()[1])
            elif line.startswith("MemAvailable:"):
                mem_available_kb = int(line.split()[1])
        if mem_total_kb is None or mem_available_kb is None:
            return None
        used_kb = mem_total_kb - mem_available_kb
        return round(used_kb / (1024 * 1024), 2)
    except (OSError, ValueError, IndexError):
        return None


def _pressure_some_avg60(resource: str, proc_root: Path | None = None) -> float | None:
    root = proc_root or Path("/proc")
    try:
        for line in (root / "pressure" / resource).read_text(encoding="utf-8").splitlines():
            if line.startswith("some "):
                fields = dict(part.split("=", 1) for part in line.split()[1:])
                return float(fields["avg60"])
    except (OSError, ValueError, KeyError):
        return None
    return None


def _pressure_io_snapshot(proc_root: Path | None = None) -> dict[str, Any] | None:
    root = proc_root or Path("/proc")
    path = root / "pressure" / "io"
    if not path.exists():
        return None
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return None
    result: dict[str, Any] = {}
    for line in content.strip().split("\n"):
        parts = line.split()
        if not parts:
            continue
        kind = parts[0]
        metrics: dict[str, float] = {}
        for part in parts[1:]:
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            if key in {"avg10", "avg60", "avg300"}:
                metrics[key] = float(value)
        if metrics:
            result[kind] = metrics
    return result or None


_AGENT_CLI_NAMES = frozenset(
    {
        "claude",
        "codex",
        "agy",
        "antigravity",
        "gemini",
        "opencode",
        "qwen",
        "cursor-agent",
    }
)
_AGENT_CLI_CMD_RE = re.compile(
    r"(?:^|[/\\\s\"'])(claude|codex|agy|antigravity|gemini|opencode|qwen|cursor-agent)(?:\.exe|\.cmd|\.ps1|\.js|\.mjs)?(?:$|[\s\"'/\\])",
    re.IGNORECASE,
)
_FLEET_LANE_MARKERS = (
    "lane-launch",
    "launch-claude-",
    "launch-codex-",
    "launch-agy-",
    "launch-gemini-",
    "launch-opencode-",
    "launch-qwen-",
    "launch-grok-",
    "launch-muse-",
    "launch-subq-",
    "subq-lane",
    "runner-scheduler",
    "fleet_lane",
    "fleet-lane",
)
_OPENBOT_INTERNAL_MARKERS = (
    "openbot.exe",
    "openbot\\resources",
    "openbot/resources",
    "antigravity-acp",
    "openbot-mcp",
)
_FLEET_OR_OPENBOT_MARKERS = _FLEET_LANE_MARKERS + _OPENBOT_INTERNAL_MARKERS


def _normalize_proc_name(name: str) -> str:
    base = name.strip().lower()
    for suffix in (".exe", ".cmd", ".ps1"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


def _is_agent_cli_process(name: str, cmdline: str) -> bool:
    norm = _normalize_proc_name(name)
    if norm in _AGENT_CLI_NAMES:
        return True
    if norm in {"node", "nodejs", "python", "python3", "pwsh", "powershell", "cmd", "sh", "bash", "zsh"}:
        low = cmdline.lower()
        if any(m in low for m in _FLEET_OR_OPENBOT_MARKERS):
            return False
        if "cli.js" in low or "/bin/" in low or "\\bin\\" in low or "\\npm\\" in low or "npx " in low:
            return bool(_AGENT_CLI_CMD_RE.search(cmdline))
    return False


def _is_openbot_internal_process(name: str, cmdline: str) -> bool:
    low_name = name.strip().lower()
    low_cmd = cmdline.lower()
    if low_name in {"openbot.exe", "openbot", "antigravity-acp.exe", "antigravity-acp"}:
        return True
    return any(marker in low_cmd for marker in _OPENBOT_INTERNAL_MARKERS)


def _is_fleet_lane_process(cmdline: str) -> bool:
    low_cmd = cmdline.lower()
    return any(marker in low_cmd for marker in _FLEET_LANE_MARKERS)


def count_cli_sessions_from_procs(procs: list[dict[str, Any]]) -> dict[str, int]:
    """Classify rootmost agent CLI processes into manual vs fleet-automated counts (zero PII)."""
    by_pid: dict[int, dict[str, Any]] = {}
    for proc in procs:
        try:
            pid = int(proc["pid"])
            ppid = int(proc.get("ppid", 0))
        except (KeyError, TypeError, ValueError):
            continue
        by_pid[pid] = {
            "pid": pid,
            "ppid": ppid,
            "name": str(proc.get("name") or ""),
            "cmdline": str(proc.get("cmdline") or ""),
        }

    agent_cache: dict[int, bool] = {}

    def classify_tree(pid: int) -> str:
        """Return 'openbot', 'fleet', or 'manual' by walking the process ancestor chain."""
        seen: set[int] = set()
        curr = pid
        found_fleet = False
        while curr in by_pid and curr not in seen:
            seen.add(curr)
            info = by_pid[curr]
            if _is_openbot_internal_process(info["name"], info["cmdline"]):
                return "openbot"
            if _is_fleet_lane_process(info["cmdline"]):
                found_fleet = True
            curr = info["ppid"]
        return "fleet" if found_fleet else "manual"

    def is_agent(pid: int) -> bool:
        if pid not in agent_cache:
            info = by_pid[pid]
            agent_cache[pid] = _is_agent_cli_process(info["name"], info["cmdline"])
        return agent_cache[pid]

    def has_agent_ancestor(pid: int) -> bool:
        seen: set[int] = {pid}
        curr = by_pid[pid]["ppid"]
        while curr in by_pid and curr not in seen:
            seen.add(curr)
            if is_agent(curr):
                return True
            curr = by_pid[curr]["ppid"]
        return False

    manual = 0
    fleet = 0
    for pid in by_pid:
        if is_agent(pid) and not has_agent_ancestor(pid):
            bucket = classify_tree(pid)
            if bucket == "manual":
                manual += 1
            elif bucket == "fleet":
                fleet += 1
    return {"manual": manual, "fleet": fleet}


def count_manual_cli_sessions_from_procs(procs: list[dict[str, Any]]) -> int:
    """Count rootmost non-fleet, non-OpenBot agent CLI processes (count-only, zero PII)."""
    return count_cli_sessions_from_procs(procs)["manual"]


def count_manual_cli_sessions_from_proc(proc_root: Path | None = None) -> dict[str, Any]:
    """Read Linux/WSL /proc strictly in-memory and return count-only CLI session counts."""
    root = proc_root or Path("/proc")
    if not root.is_dir():
        return {"manual": None, "status": "unknown", "source": "linux-proc"}
    procs: list[dict[str, Any]] = []
    try:
        for entry in root.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                stat_text = (entry / "stat").read_text(encoding="utf-8", errors="ignore")
                rparen = stat_text.rfind(")")
                if rparen == -1:
                    continue
                comm = stat_text[stat_text.find("(") + 1 : rparen]
                rest = stat_text[rparen + 2 :].split()
                ppid = int(rest[1]) if len(rest) > 1 else 0
                raw_cmd = (entry / "cmdline").read_bytes()
                cmdline = raw_cmd.replace(b"\x00", b" ").decode("utf-8", errors="ignore").strip()
            except (OSError, ValueError, IndexError):
                continue
            procs.append({"pid": pid, "ppid": ppid, "name": comm, "cmdline": cmdline})
    except OSError:
        return {"manual": None, "status": "unknown", "source": "linux-proc"}
    counts = count_cli_sessions_from_procs(procs)
    return {
        "manual": counts["manual"],
        "fleet": counts["fleet"],
        "status": "ok",
        "source": "linux-proc",
    }


def _parse_windows_gpu_block(data: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize GPU probe fields from the Windows PowerShell probe (never fake 0)."""
    source = str(data.get("gpu_source") or "").strip()
    if not source or source == "none":
        return None
    raw_util = data.get("gpu_util_percent")
    if not isinstance(raw_util, (int, float)) or isinstance(raw_util, bool):
        return None
    util = round(max(0.0, min(100.0, float(raw_util))), 1)
    name = str(data.get("gpu_name") or "").strip()
    if source == "nvidia-smi":
        vram_used = data.get("gpu_vram_used_mb")
        vram_total = data.get("gpu_vram_total_mb")
        gpu_entry: dict[str, Any] = {
            "name": name or "NVIDIA GPU",
            "utilization_percent": util,
            "gpu_util_percent": util,
            "kind": "discrete",
            "source": "nvidia-smi",
        }
        if (
            isinstance(vram_used, (int, float))
            and not isinstance(vram_used, bool)
            and isinstance(vram_total, (int, float))
            and not isinstance(vram_total, bool)
            and float(vram_total) > 0
        ):
            used_f = float(vram_used)
            total_f = float(vram_total)
            gpu_entry["vram_used_mb"] = used_f
            gpu_entry["vram_total_mb"] = total_f
            gpu_entry["vram_percent"] = round(used_f / total_f * 100.0, 1)
        return {"status": "ok", "source": "nvidia-smi", "count": 1, "gpus": [gpu_entry]}
    if source == "windows-gpu-counter":
        return {
            "status": "ok",
            "source": "windows-gpu-counter",
            "count": 1,
            "gpus": [
                {
                    "name": name or "Integrated GPU",
                    "utilization_percent": util,
                    "gpu_util_percent": util,
                    "kind": "integrated",
                    "source": "windows-gpu-counter",
                }
            ],
        }
    return None


def detect_linux_drm_gpu_status(*, drm_root: Path | None = None) -> dict[str, Any] | None:
    """Detect whether a native Linux host has integrated-only DRM graphics vs no GPU."""
    root = drm_root or Path("/sys/class/drm")
    if not root.is_dir():
        return None
    try:
        cards = [
            entry
            for entry in sorted(root.iterdir())
            if re.fullmatch(r"card\d+", entry.name) and (entry / "device" / "vendor").is_file()
        ]
    except OSError:
        return None
    if not cards:
        return {"status": "none", "source": "linux-drm", "count": 0, "gpus": []}
    return {
        "status": "integrated_only",
        "source": "linux-drm",
        "count": 0,
        "gpus": [],
        "integrated_only": True,
    }


def _windows_cpu_ram_probe_json() -> dict[str, Any] | None:
    """Fast isolated PowerShell probe for Windows CPU/RAM/vmmemWSL only (~1.2s)."""
    from system_utils import _run_windows_powershell_json  # noqa: PLC0415

    command = r"""
$ProgressPreference = 'SilentlyContinue'
$cpu = (Get-CimInstance Win32_PerfFormattedData_PerfOS_Processor -Filter "Name='_Total'").PercentProcessorTime
$os = Get-CimInstance Win32_OperatingSystem
$total = [double]$os.TotalVisibleMemorySize * 1KB
$free = [double]$os.FreePhysicalMemory * 1KB
$used = $total - $free
$vmmem = Get-Process -Name 'vmmemWSL' -ErrorAction SilentlyContinue | Select-Object -First 1
$vmmem_gb = if ($vmmem) { [math]::Round($vmmem.WorkingSet64 / 1GB, 2) } else { $null }
[pscustomobject]@{
  cpu_percent = [math]::Round([double]$cpu, 1)
  memory_total_gb = [math]::Round($total / 1GB, 1)
  memory_used_gb = [math]::Round($used / 1GB, 1)
  memory_available_gb = [math]::Round($free / 1GB, 1)
  memory_percent = [math]::Round(($used / $total) * 100, 1)
  vmmemwsl_working_set_gb = $vmmem_gb
} | ConvertTo-Json -Compress
"""
    data = _run_windows_powershell_json(
        command,
        deadline=time.monotonic() + 8.0,
        per_call_timeout=8.0,
    )
    return data if isinstance(data, dict) else None


def _windows_gpu_probe_json() -> dict[str, Any] | None:
    """Isolated lightweight PowerShell GPU probe (nvidia-smi or CIM GPU Engine ~1.3s)."""
    from system_utils import _run_windows_powershell_json  # noqa: PLC0415

    command = r"""
$ProgressPreference = 'SilentlyContinue'
$gpu_source = 'none'
$gpu_name = $null
$gpu_util = $null
$gpu_vram_used = $null
$gpu_vram_total = $null
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
  $nvOut = nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total `
    --format=csv,noheader,nounits 2>$null
  $nv = $nvOut | Select-Object -First 1
  if ($nv -and ($nv -match '^(.+?),\s*([\d.]+),\s*([\d.]+),\s*([\d.]+)$')) {
    $gpu_source = 'nvidia-smi'
    $gpu_name = $Matches[1].Trim()
    $gpu_util = [double]$Matches[2]
    $gpu_vram_used = [double]$Matches[3]
    $gpu_vram_total = [double]$Matches[4]
  }
} else {
  $rows = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine `
    -Property Name,UtilizationPercentage -ErrorAction SilentlyContinue
  if ($rows) {
    $byEng = @{}
    foreach ($r in $rows) {
      $eng = $r.Name -replace '^pid_\d+_',''
      $byEng[$eng] = [double]$byEng[$eng] + [double]$r.UtilizationPercentage
    }
    $maxUtil = ($byEng.Values | Measure-Object -Maximum).Maximum
    if ($null -ne $maxUtil) {
      $gpu_source = 'windows-gpu-counter'
      $gpu_util = [math]::Round([math]::Min(100, [double]$maxUtil), 1)
      $vc = Get-CimInstance Win32_VideoController -Property Name -ErrorAction SilentlyContinue | Select-Object -First 1
      $gpu_name = if ($vc -and $vc.Name) { [string]$vc.Name } else { 'Integrated GPU' }
    }
  }
}
[pscustomobject]@{
  gpu_source = $gpu_source
  gpu_name = $gpu_name
  gpu_util_percent = $gpu_util
  gpu_vram_used_mb = $gpu_vram_used
  gpu_vram_total_mb = $gpu_vram_total
} | ConvertTo-Json -Compress
"""
    data = _run_windows_powershell_json(
        command,
        deadline=time.monotonic() + 8.0,
        per_call_timeout=8.0,
    )
    return data if isinstance(data, dict) else None


def _windows_cli_probe_json() -> dict[str, Any] | None:
    """Isolated lightweight PowerShell probe for count-only manual/fleet CLI sessions (~1.2s)."""
    from system_utils import _run_windows_powershell_json  # noqa: PLC0415

    command = r"""
$ProgressPreference = 'SilentlyContinue'
$procs = Get-CimInstance Win32_Process -Property ProcessId,ParentProcessId,Name,CommandLine -ErrorAction Stop
$byPid = @{}
foreach ($p in $procs) { $byPid[[int]$p.ProcessId] = $p }
$directNames = @('claude','codex','agy','antigravity','gemini','opencode','qwen','cursor-agent')
$wrapperNames = @('node','nodejs','python','python3','pwsh','powershell','cmd')
$fleetParts = @(
  'lane-launch', 'launch-claude-', 'launch-codex-', 'launch-agy-', 'launch-gemini-',
  'launch-opencode-', 'launch-qwen-', 'launch-grok-', 'launch-muse-', 'launch-subq-',
  'subq-lane', 'runner-scheduler', 'fleet_lane', 'fleet-lane'
)
$fleetRx = $fleetParts -join '|'
$openbotRx = 'openbot\.exe|openbot\\resources|openbot/resources|antigravity-acp|openbot-mcp'
$excludeRx = "$fleetRx|$openbotRx"
$agentCmdRx = '(?i)(^|[/\\\s"''])(claude|codex|agy|antigravity|gemini|opencode|qwen|cursor-agent)' +
  '(\.exe|\.cmd|\.ps1|\.js|\.mjs)?($|[\s"''])'
$obNames = @('openbot.exe','openbot','antigravity-acp.exe','antigravity-acp')
function Test-AgentProc($p) {
  $n = ([string]$p.Name).ToLower() -replace '\.(exe|cmd|ps1)$',''
  if ($directNames -contains $n) { return $true }
  if ($wrapperNames -contains $n) {
    $c = [string]$p.CommandLine
    $isCliPath = $c -match 'cli\.js|\\npm\\|\\bin\\|/bin/|npx '
    if ($c -and ($c -notmatch $excludeRx) -and $isCliPath -and ($c -match $agentCmdRx)) { return $true }
  }
  return $false
}
function Get-TreeBucket($pid0) {
  $seen = @{}; $cur = $pid0; $isFleet = $false
  while ($byPid.ContainsKey($cur) -and -not $seen.ContainsKey($cur)) {
    $seen[$cur] = $true; $p = $byPid[$cur]
    $n = ([string]$p.Name).ToLower(); $c = [string]$p.CommandLine
    if (($obNames -contains $n) -or ($c -and ($c -match $openbotRx))) { return 'openbot' }
    if ($c -and ($c -match $fleetRx)) { $isFleet = $true }
    $cur = [int]$p.ParentProcessId
  }
  if ($isFleet) { return 'fleet' }
  return 'manual'
}
function Test-AgentAncestor($pid0) {
  $seen = @{ $pid0 = $true }; $cur = [int]$byPid[$pid0].ParentProcessId
  while ($byPid.ContainsKey($cur) -and -not $seen.ContainsKey($cur)) {
    $seen[$cur] = $true
    if (Test-AgentProc $byPid[$cur]) { return $true }
    $cur = [int]$byPid[$cur].ParentProcessId
  }
  return $false
}
$manual = 0; $fleet = 0
foreach ($p in $procs) {
  $k = [int]$p.ProcessId
  if ((Test-AgentProc $p) -and -not (Test-AgentAncestor $k)) {
    $b = Get-TreeBucket $k
    if ($b -eq 'manual') { $manual++ }
    elseif ($b -eq 'fleet') { $fleet++ }
  }
}
[pscustomobject]@{ manual = $manual; fleet = $fleet } | ConvertTo-Json -Compress
"""
    data = _run_windows_powershell_json(
        command,
        deadline=time.monotonic() + 8.0,
        per_call_timeout=8.0,
    )
    return data if isinstance(data, dict) else None


def _windows_host_probe_json() -> dict[str, Any] | None:
    """Isolated Windows probes for CPU/RAM, GPU, and count-only CLI sessions (#5177).

    CPU/RAM is probed first in its own lightweight call so a slow or failing GPU
    or process-tree probe can never blank host CPU and memory metrics.
    """
    if not _expects_windows_host_metrics():
        return None

    try:
        data = _windows_cpu_ram_probe_json()
    except Exception as exc:  # noqa: BLE001
        logger.debug("Windows CPU/RAM probe failed: %s", exc)
        return None
    if not isinstance(data, dict):
        return None
    try:
        result: dict[str, Any] = {
            "cpu_percent": float(data["cpu_percent"]),
            "memory_total_gb": float(data["memory_total_gb"]),
            "memory_used_gb": float(data["memory_used_gb"]),
            "memory_available_gb": float(data["memory_available_gb"]),
            "memory_percent": float(data["memory_percent"]),
            "vmmemwsl_working_set_gb": (
                float(data["vmmemwsl_working_set_gb"]) if data.get("vmmemwsl_working_set_gb") is not None else None
            ),
        }
    except (TypeError, ValueError, KeyError):
        return None

    try:
        gpu_data = _windows_gpu_probe_json()
        if isinstance(gpu_data, dict):
            gpu_block = _parse_windows_gpu_block(gpu_data)
            if gpu_block is not None:
                result["gpu"] = gpu_block
    except Exception as exc:  # noqa: BLE001
        logger.debug("Windows GPU probe failed (CPU/RAM preserved): %s", exc)

    try:
        cli_data = _windows_cli_probe_json()
        if isinstance(cli_data, dict):
            raw_manual = cli_data.get("manual")
            if isinstance(raw_manual, (int, float)) and not isinstance(raw_manual, bool) and int(raw_manual) >= 0:
                result["manual_cli_sessions"] = int(raw_manual)
            raw_fleet = cli_data.get("fleet")
            if isinstance(raw_fleet, (int, float)) and not isinstance(raw_fleet, bool) and int(raw_fleet) >= 0:
                result["fleet_cli_sessions"] = int(raw_fleet)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Windows CLI probe failed (CPU/RAM preserved): %s", exc)

    return result


def _disk_at(path: str) -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"path": path, "status": "unavailable"}
    total_gb = round(usage.total / 1e9, 1)
    used_gb = round(usage.used / 1e9, 1)
    free_gb = round(usage.free / 1e9, 1)
    percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
    return {
        "path": path,
        "total_gb": total_gb,
        "used_gb": used_gb,
        "free_gb": free_gb,
        "percent": percent,
    }


def _disk_snapshots() -> dict[str, Any]:
    paths = []
    primary = str(RUNNER_BASE_DIR) if RUNNER_BASE_DIR.exists() else "/"
    paths.append(primary)
    if "microsoft" in platform.uname().release.lower():
        paths.append("/mnt/c")
    disks: dict[str, Any] = {}
    for path in dict.fromkeys(paths):
        disks[path] = _disk_at(path)
    return {"primary_path": primary, "by_path": disks}


MAX_STALE_WINDOWS_SAMPLE_S = 900.0


def _last_good_windows_sample() -> tuple[dict[str, Any] | None, float | None]:
    """Return the previous cache's windows block and its true age (#5181).

    Age is measured from the sample's original ``sampled_at`` (preserved inside
    a reused stale block) so repeated failures cannot reset the clock, and a
    sample older than ``MAX_STALE_WINDOWS_SAMPLE_S`` is not reused.
    """
    result = read_cache()
    payload = result.payload or {}
    raw = payload.get("windows")
    if not isinstance(raw, dict):
        return None, None
    cpu = raw.get("cpu_percent")
    mem = raw.get("memory_percent")
    if not (isinstance(cpu, (int, float)) and isinstance(mem, (int, float))):
        return None, None
    windows: dict[str, Any] = dict(raw)
    original = _parse_sampled_at(windows.get("sampled_at")) or _parse_sampled_at(payload.get("sampled_at"))
    age = _cache_age_seconds(original) if original is not None else result.age_seconds
    if age is not None and age > MAX_STALE_WINDOWS_SAMPLE_S:
        return None, age
    if original is not None:
        windows["sampled_at"] = original.isoformat()
    return windows, age


def _powershell_diagnostics_block(windows_stale: bool) -> dict[str, Any]:
    """Timeout/failure counters from system_utils, zeroed if unavailable."""
    block: dict[str, Any] = {"timeout_count": 0, "failure_count": 0, "windows_stale": windows_stale}
    try:
        from system_utils import get_powershell_diagnostics  # noqa: PLC0415

        diag = get_powershell_diagnostics()
    except Exception:  # noqa: BLE001 - diagnostics must never break sampling
        return block
    block["timeout_count"] = int(diag.get("timeout_count", 0))
    block["failure_count"] = int(diag.get("failure_count", 0))
    if "default_timeout_s" in diag:
        block["default_timeout_s"] = diag["default_timeout_s"]
    return block


def sample_host_metrics(*, proc_root: Path | None = None) -> dict[str, Any]:
    """Collect one probe sample (expensive path; background timer only)."""
    windows = _windows_host_probe_json()
    windows_stale = windows is None
    if windows is None:
        # #5181: a timed-out/failed probe reuses the last good windows sample
        # marked stale (with its age) instead of overwriting host_metrics.json
        # with windows:null / null cpu+memory percents.
        last_good, stale_age = _last_good_windows_sample()
        if last_good is not None:
            windows = {
                **last_good,
                "stale": True,
                "stale_age_seconds": round(stale_age, 1) if stale_age is not None else None,
            }
    wsl_block: dict[str, Any] = {
        "mem_available_gb": _read_proc_mem_available_gb(proc_root),
        "memory_used_gb": _read_proc_wsl_memory_used_gb(proc_root),
        "psi": {
            "cpu_some_avg60": _pressure_some_avg60("cpu", proc_root),
            "memory_some_avg60": _pressure_some_avg60("memory", proc_root),
        },
        "io_pressure": _pressure_io_snapshot(proc_root),
    }

    gpu_block: dict[str, Any] | None = None
    if isinstance(windows, dict) and isinstance(windows.get("gpu"), dict):
        gpu_block = windows["gpu"]
    elif not _expects_windows_host_metrics():
        gpu_block = detect_linux_drm_gpu_status()

    proc_cli = count_manual_cli_sessions_from_proc(proc_root)
    win_manual = windows.get("manual_cli_sessions") if isinstance(windows, dict) else None
    win_fleet = windows.get("fleet_cli_sessions") if isinstance(windows, dict) else None
    proc_manual = proc_cli.get("manual") if proc_cli.get("status") == "ok" else None
    proc_fleet = proc_cli.get("fleet") if proc_cli.get("status") == "ok" else None
    if _expects_windows_host_metrics():
        if isinstance(win_manual, int):
            total_manual = win_manual + (proc_manual if isinstance(proc_manual, int) else 0)
            cli_sessions_block: dict[str, Any] = {
                "manual": total_manual,
                "status": "ok",
                "source": "windows-process-tree",
            }
            if isinstance(win_fleet, int):
                cli_sessions_block["fleet"] = win_fleet + (proc_fleet if isinstance(proc_fleet, int) else 0)
        else:
            cli_sessions_block = {"manual": None, "status": "unknown", "source": "windows-process-tree"}
    else:
        cli_sessions_block = proc_cli

    payload: dict[str, Any] = {
        "schema_version": CACHE_SCHEMA_VERSION,
        "sampled_at": datetime.now(UTC).isoformat(),
        "hostname": HOSTNAME or platform.node(),
        "windows": windows,
        "wsl": wsl_block,
        "disk": _disk_snapshots(),
        "cli_sessions": cli_sessions_block,
        "powershell_diagnostics": _powershell_diagnostics_block(windows_stale),
    }
    if gpu_block is not None:
        payload["gpu"] = gpu_block
    return payload


def cache_meta_for_api(result: CacheReadResult) -> dict[str, Any]:
    """Telemetry block embedded in ``/api/system`` for operators and #4310."""
    base: dict[str, Any] = {
        "status": result.status if result.status != "missing" else "unknown",
        "path": str(result.path),
        "stale_after_s": DEFAULT_STALE_AFTER_S,
        "sample_interval_s": DEFAULT_SAMPLE_INTERVAL_S,
    }
    if result.age_seconds is not None:
        base["age_seconds"] = round(result.age_seconds, 1)
    if result.payload and result.status == "stale":
        base["reason"] = "cache older than stale threshold"
    if result.status == "missing":
        base["reason"] = "cache file missing or unreadable"
    return base


def _expects_windows_host_metrics() -> bool:
    return "microsoft" in platform.uname().release.lower()


def _windows_metrics_complete(block: object) -> bool:
    if not isinstance(block, dict):
        return False
    if block.get("stale"):
        return False
    cpu = block.get("cpu_percent")
    mem = block.get("memory_percent")
    return isinstance(cpu, (int, float)) and isinstance(mem, (int, float))


def windows_host_from_cache() -> dict[str, float] | None:
    """Fresh Windows host CPU/RAM for legacy ``_windows_host_resource_snapshot`` shape."""
    result = read_cache()
    if not result.is_usable:
        return None
    payload = result.payload or {}
    windows = payload.get("windows")
    if not isinstance(windows, dict) or windows.get("stale"):
        return None
    try:
        return {
            "cpu_percent": float(windows["cpu_percent"]),
            "memory_total_gb": float(windows["memory_total_gb"]),
            "memory_used_gb": float(windows["memory_used_gb"]),
            "memory_available_gb": float(windows["memory_available_gb"]),
            "memory_percent": float(windows["memory_percent"]),
        }
    except (TypeError, ValueError, KeyError):
        return None


def gpu_from_cache() -> dict[str, Any] | None:
    """Return fresh cached GPU telemetry from host_metrics.json, or None when stale/missing."""
    result = read_cache()
    if not result.is_usable:
        return None
    payload = result.payload or {}
    windows = payload.get("windows")
    windows_stale = isinstance(windows, dict) and bool(windows.get("stale"))
    gpu = payload.get("gpu")
    if isinstance(gpu, dict) and gpu and not windows_stale:
        return dict(gpu)
    if not windows_stale and isinstance(windows, dict) and isinstance(windows.get("gpu"), dict) and windows["gpu"]:
        return dict(windows["gpu"])
    return None


def cli_sessions_from_cache() -> dict[str, Any] | None:
    """Return fresh count-only manual CLI session summary from host_metrics.json (no PII)."""
    result = read_cache()
    if not result.is_usable:
        return None
    payload = result.payload or {}
    raw = payload.get("cli_sessions")
    if not isinstance(raw, dict):
        return None
    manual = raw.get("manual")
    status = str(raw.get("status") or "unknown")
    source = str(raw.get("source") or "cache")
    if status != "ok" or not isinstance(manual, int) or isinstance(manual, bool) or manual < 0:
        return {"manual": None, "status": "unknown", "source": source}
    out: dict[str, Any] = {"manual": manual, "status": "ok", "source": source}
    fleet = raw.get("fleet")
    if isinstance(fleet, int) and not isinstance(fleet, bool) and fleet >= 0:
        out["fleet"] = fleet
    return out


def metrics_view_for_gauge(result: CacheReadResult) -> dict[str, Any] | None:
    """Shape consumed by ``host_health.build_host_health_gauge`` / ``HostMetricsProvider``."""
    if not result.is_usable:
        return None
    payload = result.payload or {}
    raw_windows = payload.get("windows")
    windows: dict[str, Any] = raw_windows if isinstance(raw_windows, dict) else {}
    raw_wsl = payload.get("wsl")
    wsl: dict[str, Any] = raw_wsl if isinstance(raw_wsl, dict) else {}
    windows_ok = _windows_metrics_complete(windows)
    if _expects_windows_host_metrics() and not windows_ok:
        return {
            "status": "degraded",
            "source": "cache",
            "sampled_at": payload.get("sampled_at"),
            "reason": "windows host metrics missing from fresh cache (probe failed or incomplete)",
            "cpu": {"percent": None},
            "memory": {
                "percent": None,
                "windows_percent": None,
                "wsl_used_gb": wsl.get("memory_used_gb"),
                "vmmemwsl_working_set_gb": None,
            },
            "wsl": wsl,
            "disk": payload.get("disk"),
        }
    cpu = windows.get("cpu_percent")
    mem = windows.get("memory_percent")
    view: dict[str, Any] = {
        "status": "ok",
        "source": "cache",
        "sampled_at": payload.get("sampled_at"),
        "cpu": {"percent": float(cpu) if isinstance(cpu, (int, float)) else None},
        "memory": {
            "percent": float(mem) if isinstance(mem, (int, float)) else None,
            "windows_percent": float(mem) if isinstance(mem, (int, float)) else None,
            "wsl_used_gb": wsl.get("memory_used_gb"),
            "vmmemwsl_working_set_gb": windows.get("vmmemwsl_working_set_gb"),
        },
        "wsl": wsl,
        "disk": payload.get("disk"),
    }
    return view


class CachedHostMetricsProvider:
    """#4309 provider wired from ``host_metrics.get_host_metrics_provider``."""

    def read_cached(self, host: str) -> dict[str, Any] | None:
        local = normalize_host_key(HOSTNAME or platform.node())
        if normalize_host_key(host) != local:
            return None
        result = read_cache()
        if not result.is_usable:
            return {"status": "unknown", "source": "cache", "cache_status": result.status}
        return metrics_view_for_gauge(result)


def scheduler_cached_wsl_mem_available_gb() -> float | None:
    result = read_cache()
    if not result.is_usable:
        return None
    wsl = (result.payload or {}).get("wsl")
    if not isinstance(wsl, dict):
        return None
    value = wsl.get("mem_available_gb")
    return float(value) if isinstance(value, (int, float)) else None


def scheduler_cached_memory_psi_avg60() -> float | None:
    result = read_cache()
    if not result.is_usable:
        return None
    wsl = (result.payload or {}).get("wsl")
    if not isinstance(wsl, dict):
        return None
    psi = wsl.get("psi")
    if not isinstance(psi, dict):
        return None
    value = psi.get("memory_some_avg60")
    return float(value) if isinstance(value, (int, float)) else None


def scheduler_cached_disk_free_gb(disk_path: str) -> float | None:
    result = read_cache()
    if not result.is_usable:
        return None
    disk = (result.payload or {}).get("disk")
    if not isinstance(disk, dict):
        return None
    by_path = disk.get("by_path")
    if isinstance(by_path, dict) and disk_path in by_path:
        entry = by_path[disk_path]
        if isinstance(entry, dict):
            value = entry.get("free_gb")
            return float(value) if isinstance(value, (int, float)) else None
    return None
