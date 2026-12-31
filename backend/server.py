# ruff: noqa: B008, E402
# The worker contract must run before imports initialize process-local state.
#!/usr/bin/env python3
"""
D-sorganization Runner Dashboard — FastAPI Backend
===================================================
Provides a REST API that:
  - Proxies GitHub's org runner & workflow APIs
  - Controls local systemd runner services (start/stop)
  - Reports real-time system metrics (CPU, RAM, disk, GPU/VRAM)
  - Tracks per-runner resource usage
  - Lists and dispatches GitHub Actions workflows (WorkflowsTab)

Usage:
    pip install fastapi uvicorn psutil PyYAML --break-system-packages
    python server.py

Then open http://localhost:8321 in your browser.
"""

import asyncio
import contextlib
import datetime as _dt_mod
import errno
import faulthandler
import json
import logging
import logging.handlers
import os
import platform
import random
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import time
from collections import deque
from pathlib import Path
from typing import Any


def _require_single_worker() -> None:
    """Refuse unsafe worker counts before importing process-local state (#3029)."""
    counts = [os.environ.get(name, "1") for name in ("WORKERS", "WEB_CONCURRENCY")]
    # Also cover `uvicorn server:asgi_app --workers N` and --workers=N.
    for index, arg in enumerate(sys.argv[1:], start=1):
        if arg == "--workers" and index + 1 < len(sys.argv):
            counts.append(sys.argv[index + 1])
        elif arg.startswith("--workers="):
            counts.append(arg.partition("=")[2])
    for raw in counts:
        try:
            count = int(raw)
        except ValueError:
            continue  # The existing configuration parser handles malformed values.
        if count > 1:
            message = (
                "Runner Dashboard: single-worker is the only supported mode; "
                "use WORKERS=1 and uvicorn --workers 1. Leases, locks, rate limiters, "
                "bearer tokens and event sequences are process-local."
            )
            logging.getLogger(__name__).critical(message)
            raise SystemExit(1)


def _enable_fault_diagnostics() -> None:
    """Enable faulthandler and SIGUSR1 thread dumps for diagnosing event-loop hangs."""
    faulthandler.enable(all_threads=True)
    sigusr1 = getattr(signal, "SIGUSR1", None)
    register = getattr(faulthandler, "register", None)
    if sigusr1 is not None and register is not None:
        register(sigusr1, all_threads=True, chain=False)


_require_single_worker()
_enable_fault_diagnostics()

# Issue #3248: the Docker CMD invokes this module as `python -m backend.server`
# from WORKDIR /app, where sys.path[0] is /app (not /app/backend). The
# unqualified sibling imports just below (browser_ingress_guard etc.) only
# resolve once backend/ itself is on sys.path, so this guard must run first.
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

# systemd watchdog / ready notification (issue #391 AC-3)
try:
    from systemd.daemon import notify as _sd_notify
except ImportError:
    _sd_notify = None

import httpx  # noqa: E402
from browser_ingress_guard import BrowserIngressMiddleware  # noqa: E402
from browser_sessions import BrowserSessionMiddleware  # noqa: E402
from cloudflare_access import CloudflareAccessValidator  # noqa: E402
from fastapi import Depends, FastAPI, HTTPException, Request  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import (  # noqa: E402
    FileResponse,
    HTMLResponse,
    JSONResponse,
)
from fastapi.staticfiles import StaticFiles  # noqa: E402
from identity import Principal, require_scope  # noqa: B008, E402
from middleware import DEFAULT_MAX_BODY_SIZE, MaxBodySizeMiddleware  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402
from routers import admin as admin_router  # noqa: E402
from routers import auth as auth_router  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.middleware.gzip import GZipMiddleware  # noqa: E402
from tailnet_identity import build_asgi_app  # noqa: E402

# Re-affirms the Issue #3248 guard above; kept here (idempotent, see the
# `not in sys.path` check) so this statement still separates the two
# sibling-import blocks for import-sort tooling, as it always has.
BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import agent_dispatch_router as agent_dispatch_router  # noqa: E402
import agent_remediation as agent_remediation  # noqa: E402
import auth_webauthn as _auth_webauthn_router  # noqa: E402
import config_schema as config_schema  # noqa: E402
import dashboard_config as dashboard_config  # noqa: E402
import deployment_drift as deployment_drift  # noqa: E402
import dispatch_contract as dispatch_contract  # noqa: E402
import gh_utils as gh_utils  # noqa: E402
import health as _health_router  # noqa: E402
import issue_inventory as issue_inventory  # noqa: E402
import lease_synchronizer as lease_synchronizer  # noqa: E402
import linear_inventory as linear_inventory  # noqa: E402
import metrics as _metrics_router  # noqa: E402
import orchestration_audit as orchestration_audit  # noqa: E402
import orchestrator_api as _orchestrator_api  # noqa: E402  # Conductor integration (issue #1282)
import pr_inventory as pr_inventory  # noqa: E402
import prometheus_metrics as _prometheus_metrics_router  # noqa: E402
import proxy_utils as _proxy_utils  # noqa: E402  # single hub-proxy implementation (issue #923)
import push as _push_router  # noqa: E402
import quota_enforcement as quota_enforcement  # noqa: E402
import runner_capacity_sources  # noqa: E402
import runner_host_capacity  # noqa: E402
import unified_issue_inventory as unified_issue_inventory  # noqa: E402
import usage_monitoring as usage_monitoring  # noqa: E402
from cache_utils import cache_delete as _cache_delete  # noqa: E402
from cache_utils import cache_get as _cache_get  # noqa: E402
from cache_utils import cache_set as _cache_set  # noqa: E402
from dashboard_config import FLEET_NODES  # noqa: E402
from dashboard_config import runner_limit as _runner_limit  # noqa: E402
from dashboard_config.cache_ttls import CacheTtl  # noqa: E402
from dashboard_config.timeouts import (  # noqa: E402
    HttpTimeout,
    ResourceThreshold,
)

# Focused sub-modules extracted from server.py (issues #718, #719)
from diagnostics.keepalive_inspector import (  # noqa: E402
    _inspect_systemd_keepalive,
    _inspect_windows_keepalive,
    _inspect_wslconfig,
    _probe_detail,
)
from diagnostics_logs import attach_log_ring_buffer, validate_log_level  # noqa: E402
from drain_admission import DrainAdmissionMiddleware  # noqa: E402
from error_models import (  # noqa: E402
    from_http_exception,
    internal_error,
    validation_error,
)
from fleet_autoconfig import (  # noqa: E402
    apply_fleet_identity_from_registry,
    derive_fleet_nodes_from_registry,
)
from http_clients import initialize_http_clients, shutdown_http_clients  # noqa: E402
from local_app_monitoring import collect_local_apps  # noqa: E402
from machine_registry import (  # noqa: E402
    load_machine_registry,
    merge_registry_with_live_nodes,
)
from middleware import (  # noqa: E402
    add_security_headers,
    auth_perimeter_check,
    csrf_check,
)
from models.requests import HelpChatRequest  # noqa: E402
from peer_probe import read_peer  # noqa: E402
from platform_utils.wsl_paths import windows_repositories_root  # noqa: E402
from request_context import RequestIdMiddleware, configure_json_logging  # noqa: E402
from routers import agent_profiles as _agent_profiles_router  # noqa: E402
from routers import assessments as _assessments_router  # noqa: E402

# parse_report_metrics and sanitize_report_date moved to routers/reports.py (issue #358)
from routers import assistant as _assistant_router  # noqa: E402
from routers import (  # noqa: E402
    autoscaler_pools as _autoscaler_pools_router,
)  # issue #755
from routers import barb as _barb_router  # noqa: E402  # issue #5173
from routers import client_errors as _client_errors_router  # noqa: E402  # issue #1292
from routers import code_request_plans as _code_request_plans_router  # noqa: E402
from routers import code_requests as _code_requests_router  # noqa: E402
from routers import code_requests_board as _code_requests_board_router  # noqa: E402
from routers import code_requests_executor as _code_requests_executor_router  # noqa: E402
from routers import credentials as _credentials_router  # noqa: E402
from routers import delivery_metrics as _delivery_metrics_router  # noqa: E402  # issue #2121
from routers import deployment as _deployment_router  # noqa: E402
from routers import diagnostics as _diagnostics_router  # noqa: E402
from routers import diagnostics_logs as _diagnostics_logs_router  # noqa: E402
from routers import dispatch as _dispatch_router  # noqa: E402
from routers import escalation as _escalation_router  # noqa: E402
from routers import events as _events_router  # noqa: E402  # issue #863
from routers import fleet as _fleet_router  # noqa: E402
from routers import fleet_run_token as _fleet_run_token_router  # noqa: E402
from routers import github_app_token as _github_app_token_router  # noqa: E402
from routers import heavy_tests as _heavy_tests_router  # noqa: E402
from routers import label_guidance as _label_guidance_router  # noqa: E402  # issue #757
from routers import library as _library_router  # noqa: E402  # issue #2165
from routers import linear as _linear_router  # noqa: E402
from routers import linear_sync as _linear_sync_router  # noqa: E402  # issue #236
from routers import linear_webhook as _linear_webhook_router  # noqa: E402
from routers import orchestration as _orchestration_router  # noqa: E402
from routers import providers as _providers_router  # noqa: E402  # issue #810
from routers import queue as _queue_router  # noqa: E402
from routers import queue_diagnostics as _queue_diagnostics_router  # noqa: E402
from routers import remediation as _remediation_router  # noqa: E402
from routers import reports as _reports_router  # noqa: E402
from routers import repos as _repos_router  # noqa: E402
from routers import run_jwt as _run_jwt_router  # noqa: E402
from routers import runner_audit as _runner_audit_router  # noqa: E402  # issue #298
from routers import runner_diagnostics as _runner_diagnostics_router  # noqa: E402
from routers import runner_groups as _runner_groups_router  # noqa: E402
from routers import runners as _runners_router  # noqa: E402
from routers import runs_workflows as _runs_workflows_router  # noqa: E402
from routers import system as _system_router  # noqa: E402
from routers import usage_metrics as _usage_metrics_router  # noqa: E402
from routers import web_vitals as _web_vitals_router  # noqa: E402
from routers import workflow_stats as _workflow_stats_router  # noqa: E402  # issue #1735
from routers.queue import _queue_impl  # noqa: E402
from runners.service_control import (  # noqa: E402
    run_runner_svc,
    runner_num_from_id,
    runner_svc_path,
)
from security import (  # noqa: E402
    safe_subprocess_env,  # noqa: E402
    validate_fleet_node_url,  # noqa: E402
)
from workflows.run_enrichment import (  # noqa: E402
    _get_recent_org_repos,
)

# datetime.UTC added in Python 3.11; fall back to timezone.utc on older runtimes.
UTC = getattr(_dt_mod, "UTC", _dt_mod.timezone.utc)  # noqa: UP017
datetime = _dt_mod.datetime

# ─── Logging ──────────────────────────────────────────────────────────────────
_log_level = validate_log_level(os.environ.get("LOG_LEVEL", "INFO"))
logging.basicConfig(
    level=_log_level,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("dashboard")
# Configure JSON logging and request_id filter (issue #331).
# Must come after basicConfig so handlers are already attached.
configure_json_logging()
attach_log_ring_buffer()

# ─── Constants ────────────────────────────────────────────────────────────────
DEFAULT_LLM_MODEL = os.environ.get("DASHBOARD_LLM_MODEL", "claude-haiku-4-5-20251001")

# ─── API Key Authentication ───────────────────────────────────────────────────


def _load_or_generate_api_key() -> str:
    """Return the dashboard API key, generating one if not set."""
    key_from_env = os.environ.get("DASHBOARD_API_KEY", "").strip()
    if key_from_env:
        return key_from_env
    # Try to read from persistent file
    key_file = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "runner-dashboard" / "api_key.txt"
    try:
        if key_file.exists():
            stored = key_file.read_text(encoding="utf-8").strip()
            if stored:
                return stored
    except OSError:
        pass
    # Generate a new key and persist it
    new_key = secrets.token_urlsafe(32)
    try:
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(new_key, encoding="utf-8")
        key_file.chmod(0o600)
        log.warning("Dashboard request-auth value saved in %s", key_file)
    except OSError as exc:
        log.warning("Dashboard request-auth value could not be saved to %s: %s", key_file, exc)
    return new_key


DASHBOARD_API_KEY: str = ""  # populated in _post_app_init()


def _setup_api_key() -> None:
    """Called after logging is configured to load/generate the API key."""
    global DASHBOARD_API_KEY  # noqa: PLW0603
    DASHBOARD_API_KEY = _load_or_generate_api_key()


# ─── Pydantic Input Models ────────────────────────────────────────────────────


class WorkflowDispatchBody(BaseModel):
    repository: str = Field(..., max_length=200)
    workflow_id: Any = None
    ref: str = Field(default="main", max_length=200)
    inputs: dict[str, Any] = Field(default_factory=dict)
    approved_by: str = Field(..., max_length=200)


class HeavyTestDispatchBody(BaseModel):
    repo: str = Field(..., max_length=200)
    python_version: str = Field(default="3.11", max_length=20)
    ref: str = Field(default="main", max_length=200)


class FeatureRequestDispatchBody(BaseModel):
    repository: str = Field(..., max_length=200)
    branch: str = Field(default="main", max_length=200)
    provider: str = Field(default="jules_api", max_length=100)
    prompt: str = Field(..., max_length=10000)
    standards: list[str] = Field(default_factory=list)


class AssessmentDispatchBody(BaseModel):
    repository: str = Field(..., max_length=200)
    provider: str = Field(default="jules_api", max_length=100)
    ref: str = Field(default="main", max_length=200)


class HelpChatBody(BaseModel):
    question: str = Field(..., max_length=2000)
    current_tab: str = Field(default="", max_length=100)


# ─── Bounded Cache ────────────────────────────────────────────────────────────

MAX_CACHE_SIZE = 500
_CACHE_EVICT_BATCH = 50

# CPU history ring-buffer depth (one sample per /api/system poll; 60 ≈ 1 min at 1 Hz)
_CPU_HISTORY_MAXLEN = int(os.environ.get("DASHBOARD_CPU_HISTORY_MAXLEN", "60"))
CPU_HISTORY_MAXLEN = _CPU_HISTORY_MAXLEN

# ─── Shared State Locks ───────────────────────────────────────────────────────
_remediation_history_lock: asyncio.Lock = asyncio.Lock()
# _orchestration_audit_lock moved to orchestration_audit.py (issue #359).
# Code-request locks moved to routers/code_requests.py

# ─── Configuration ────────────────────────────────────────────────────────────
ORG = os.environ.get("GITHUB_ORG", "D-sorganization")
REPO_ROOT = Path(os.environ.get("RUNNER_DASHBOARD_REPO_ROOT", BACKEND_DIR.parents[1]))
RUNNER_BASE_DIR = Path(
    os.environ.get(
        "RUNNER_BASE_DIR",
        str(Path.home() / "actions-runners"),
    )
).expanduser()
DEFAULT_NUM_RUNNERS = 12
REQUESTED_NUM_RUNNERS = int(os.environ.get("NUM_RUNNERS", str(DEFAULT_NUM_RUNNERS)))
MAX_RUNNERS = int(os.environ.get("MAX_RUNNERS", str(REQUESTED_NUM_RUNNERS)))
NUM_RUNNERS = min(REQUESTED_NUM_RUNNERS, MAX_RUNNERS)
DISK_WARN_PERCENT = float(
    os.environ.get("DASHBOARD_DISK_WARN_PERCENT", str(ResourceThreshold.DISK_WARN_PERCENT)),
)
DISK_CRITICAL_PERCENT = float(
    os.environ.get("DASHBOARD_DISK_CRITICAL_PERCENT", str(ResourceThreshold.DISK_CRITICAL_PERCENT)),
)
DISK_MIN_FREE_GB = float(
    os.environ.get("DASHBOARD_DISK_MIN_FREE_GB", str(ResourceThreshold.DISK_MIN_FREE_GB)),
)
PORT = int(os.environ.get("DASHBOARD_PORT", "8321"))
_DASHBOARD_CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "runner-dashboard"
HOSTNAME = os.environ.get("DISPLAY_NAME") or platform.node()
RUN_JOB_ENRICHMENT_LIMIT = int(os.environ.get("RUN_JOB_ENRICHMENT_LIMIT", "50"))
RUNNER_ALIASES = [item.strip() for item in os.environ.get("RUNNER_ALIASES", "").split(",") if item.strip()]
RUNNER_SCHEDULE_CONFIG = Path(
    os.environ.get(
        "RUNNER_SCHEDULE_CONFIG",
        str(Path.home() / ".config" / "runner-dashboard" / "runner-schedule.json"),
    )
).expanduser()
RUNNER_SCHEDULER_BIN = os.environ.get("RUNNER_SCHEDULER_BIN", "/usr/local/bin/runner-scheduler")
RUNNER_SCHEDULER_SERVICE = os.environ.get("RUNNER_SCHEDULER_SERVICE", "runner-scheduler.service")
RUNNER_SCHEDULER_APPLY_CMD = os.environ.get("RUNNER_SCHEDULER_APPLY_CMD", "")
SYSTEMCTL_BIN = os.environ.get("SYSTEMCTL_BIN") or shutil.which("systemctl") or "/usr/bin/systemctl"
RUNNER_SCHEDULER_STATE = Path(os.environ.get("RUNNER_SCHEDULER_STATE", "/var/lib/runner-scheduler/state.json"))
WSL_KEEPALIVE_SERVICE = os.environ.get("WSL_KEEPALIVE_SERVICE", "wsl-runner-keepalive.service")
WSL_KEEPALIVE_TASK_NAME = os.environ.get("WSL_KEEPALIVE_TASK_NAME", "WSL-Runner-KeepAlive")
DEPLOYMENT_FILE = Path(
    os.environ.get(
        "RUNNER_DASHBOARD_DEPLOYMENT_FILE",
        Path(__file__).resolve().parent.parent / "deployment.json",
    )
)
# Hub's expected dashboard version lives in runner-dashboard/VERSION and is
# bumped on every release. Nodes compare against this to detect drift.
EXPECTED_VERSION_FILE = Path(
    os.environ.get(
        "RUNNER_DASHBOARD_EXPECTED_VERSION_FILE",
        Path(__file__).resolve().parent.parent / "VERSION",
    )
)

# ─── Setup moving averages and host memory cache ────────────

_cpu_history: deque[float] = deque(maxlen=_CPU_HISTORY_MAXLEN)


def _runner_scheduler_apply_command() -> list[str]:
    if RUNNER_SCHEDULER_APPLY_CMD.strip():
        return shlex.split(RUNNER_SCHEDULER_APPLY_CMD)
    return ["sudo", "-n", SYSTEMCTL_BIN, "start", RUNNER_SCHEDULER_SERVICE]


HOST_MEMORY_GB = None
try:
    if "microsoft-standard" in platform.uname().release.lower():
        # Running in WSL -> try interop to get physical hardware capacity
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory",
            ],
            capture_output=True,
            text=True,
            timeout=5,
            env=safe_subprocess_env(),
        )
        if result.returncode == 0:
            HOST_MEMORY_GB = round(int(result.stdout.strip()) / (1024**3), 1)
except (OSError, subprocess.SubprocessError, TimeoutError, ValueError):
    pass


# Path to daily progress reports (on Windows mount from WSL2)
_default_reports_dir = windows_repositories_root() / "Repository_Management" / "docs" / "progress-tracking"
REPORTS_DIR = Path(os.environ.get("REPORTS_DIR", str(_default_reports_dir)))

# Repos with heavy-test workflows (workflow_dispatch capable)
HEAVY_TEST_REPOS = {
    "Repository_Management": {
        "workflow_file": "ci-heavy-integration-tests.yml",
        "description": ("Heavy Integration Suite — Self-hosted Runner Control Tower tests"),
        "docker_compose": "docker-compose.yml",
        "python_versions": ["3.11", "3.12"],
        "default_python": "3.12",
    },
    "UpstreamDrift": {
        "workflow_file": "heavy-tests-opt-in.yml",
        "description": ("Heavy Integration Tests (live_simulation marker) — MuJoCo, Drake, Pinocchio, Biomechanics"),
        "docker_compose": "docker-compose.yml",
        "python_versions": ["3.10", "3.11", "3.12"],
        "default_python": "3.11",
    },
}

app = FastAPI(
    title="D-sorganization Runner Dashboard",
    version=dashboard_config.VERSION,
    description="Monitor and control self-hosted GitHub Actions runners",
)

from demo_mode import demo_api_block  # noqa: E402


@app.middleware("http")
async def _demo_api_guard(request: Request, call_next):
    blocked = demo_api_block(
        request.url.path,
        enabled=os.environ.get("RUNNER_DASHBOARD_DEMO") == "1",
    )
    return blocked if blocked is not None else await call_next(request)


@app.exception_handler(gh_utils.RateLimitedError)
async def _github_rate_limited_handler(_request: Request, exc: gh_utils.RateLimitedError) -> JSONResponse:
    """Return a structured 429 instead of logging rate-limit breakers as crashes."""
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(exc.retry_after_seconds)},
        content={
            "detail": exc.detail,
            "status": "rate_limited",
            "endpoint": exc.endpoint,
            "resource_class": exc.resource_class,
            "retry_after_seconds": exc.retry_after_seconds,
        },
    )


@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException) -> JSONResponse:
    """Convert all HTTPException instances to uniform ErrorResponse JSON (issue #717)."""
    request_id = getattr(request.state, "request_id", None)
    if isinstance(exc.detail, dict):
        content: dict[str, object] = {"detail": exc.detail}
        if request_id is not None:
            content["request_id"] = request_id
        return JSONResponse(
            status_code=exc.status_code,
            content=content,
            headers=exc.headers,
        )

    error_body = from_http_exception(exc, request_id=request_id)
    return JSONResponse(
        status_code=exc.status_code,
        content=error_body.model_dump(),
        headers=exc.headers,
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Convert unhandled exceptions to 500 ErrorResponse and log with traceback (issue #717)."""
    request_id = getattr(request.state, "request_id", None)
    log.exception(
        "Unhandled exception for %s %s",
        request.method,
        request.url.path,
        extra={"request_id": request_id},
    )
    error_body = internal_error("An unexpected error occurred. Please try again.", request_id=request_id)
    return JSONResponse(
        status_code=500,
        content=error_body.model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Convert RequestValidationError to uniform ErrorResponse JSON."""
    request_id = getattr(request.state, "request_id", None)
    errors = exc.errors()
    details = []
    for err in errors:
        loc = ".".join(str(x) for x in err.get("loc", []))
        msg = err.get("msg", "validation error")
        details.append(f"{loc}: {msg}")
    detail_str = "; ".join(details)
    error_body = validation_error(detail_str, request_id=request_id)
    return JSONResponse(
        status_code=422,
        content=error_body.model_dump(),
    )


# Issue #330 — Prometheus HTTP instrumentation middleware
app.add_middleware(_prometheus_metrics_router.PrometheusMiddleware)

# ── Replay-protection store (issue #344) ─────────────────────────────────────
# Replaces the unbounded JSON file with a bounded SQLite-backed store.
from replay_store import ReplayStore, migrate_json_to_sqlite  # noqa: E402

_PROCESSED_ENVELOPES_PATH = Path.home() / "actions-runners" / "dashboard" / "processed_envelopes.json"
# Path is overridable via RUNNER_DASHBOARD_REPLAY_DB so operators with
# constrained systemd sandboxes (ProtectHome=read-only) can relocate the DB
# to any directory in their ReadWritePaths list without editing this file.
_REPLAY_STORE_PATH = Path(
    os.environ.get(
        "RUNNER_DASHBOARD_REPLAY_DB",
        str(Path.home() / "actions-runners" / "dashboard" / "replay.db"),
    )
)
_replay_store: ReplayStore = ReplayStore(_REPLAY_STORE_PATH)

# One-shot migration: import any live entries from the legacy JSON file.
migrate_json_to_sqlite(_PROCESSED_ENVELOPES_PATH, _replay_store)


async def _claim_envelope_once(envelope_id: str) -> bool:
    """Atomically claim a dispatch envelope identifier for one submission."""
    return _replay_store.claim_once(envelope_id)


async def _watchdog_heartbeat() -> None:
    """Periodic systemd watchdog heartbeat task (issue #707).

    Reads WATCHDOG_USEC from the environment (set by systemd when WatchdogSec
    is configured) and calls sd_notify("WATCHDOG=1") at half the watchdog
    period so the process always resets the watchdog before it expires.

    Pre-condition: runs as a background asyncio task; never blocks.
    Post-condition: task exits gracefully on ImportError or persistent errors.
    """
    watchdog_usec_str = os.environ.get("WATCHDOG_USEC", "")
    if watchdog_usec_str:
        try:
            watchdog_usec = int(watchdog_usec_str)
        except ValueError:
            watchdog_usec = 120_000_000  # default 120s
    else:
        watchdog_usec = 120_000_000  # default 120s

    interval_s = watchdog_usec / 1_000_000 / 2  # half-period

    _notifier = _sd_notify
    if _notifier is None:
        log.debug("watchdog_heartbeat: sd_notify unavailable, task exiting")
        return

    log.info(
        "watchdog_heartbeat: starting, period=%.1fs WATCHDOG_USEC=%s",
        interval_s,
        watchdog_usec_str or str(watchdog_usec),
    )

    while True:
        await asyncio.sleep(interval_s)
        try:
            _notifier("WATCHDOG=1")
        except Exception as exc:  # noqa: BLE001
            log.warning("watchdog_heartbeat: sd_notify failed (%s), continuing", exc)


_LEASE_REAPER_INTERVAL_S: int = max(30, int(os.environ.get("LEASE_REAPER_INTERVAL_S", "300")))


async def _lease_reaper_loop() -> None:
    """Background task: prune expired runner leases periodically (issue #708).

    Pre-condition: LEASE_REAPER_INTERVAL_S >= 30.
    Post-condition: runs until the server shuts down; logs pruned count.
    """
    assert _LEASE_REAPER_INTERVAL_S >= 30, "LEASE_REAPER_INTERVAL_S must be >= 30"
    while True:
        try:
            from runner_lease import lease_manager  # noqa: PLC0415

            removed = lease_manager.prune_expired()
            if removed:
                log.info("lease_reaper: pruned %d expired leases", removed)
        except Exception:  # noqa: BLE001
            log.exception("lease_reaper: unexpected error")
        await asyncio.sleep(_LEASE_REAPER_INTERVAL_S)


async def _periodic_replay_purge() -> None:
    """Background task: purge expired replay-store entries every hour."""
    while True:
        await asyncio.sleep(3600)
        try:
            deleted = _replay_store.purge_expired()
            if deleted:
                log.info("replay_store: periodic purge removed %d entries", deleted)
        except Exception as exc:  # noqa: BLE001
            log.warning("replay_store: periodic purge failed: %s", exc)


# ─── Background reapers and watchdogs (A1, A2) ────────────────────────────────
#
# These tasks are scheduled from ``_startup()``. Each is responsible for one
# concern — Law of Demeter: they touch the lease manager / sd_notify / replay
# store directly and nothing else. The lease reaper itself is defined above as
# ``_lease_reaper_loop`` (issue #708 + A2). The reaper polls every
# ``_LEASE_REAPER_INTERVAL_S`` seconds; both an fcntl lock on the lease file
# and the loop's exception handling protect against thrash and transient I/O.


async def _systemd_watchdog_loop() -> None:
    """Background task: reset the systemd watchdog every ``WATCHDOG_USEC / 2``.

    Without this heartbeat the dashboard appears hung to systemd after
    ``WatchdogSec`` (declared in the unit file) and is SIGABRTed. We send
    ``WATCHDOG=1`` at twice the watchdog frequency so a single missed beat
    does not trip the kernel.

    Pre-condition: ``WATCHDOG_USEC`` env var is set by systemd; absent that,
    the loop is a no-op and exits cleanly (local ``python server.py`` works
    outside systemd).

    Post-condition: each successful tick emits exactly one ``WATCHDOG=1``;
    notifier exceptions are logged but never kill the loop.
    """
    if _sd_notify is None:
        return
    raw = os.environ.get("WATCHDOG_USEC", "").strip()
    if not raw:
        return
    try:
        watchdog_usec = int(raw)
    except ValueError:
        log.warning(
            "systemd_watchdog: WATCHDOG_USEC=%r is not an integer; skipping heartbeat",
            raw,
        )
        return
    if watchdog_usec <= 0:
        return

    # Send twice as often as systemd's deadline so one stutter doesn't trip it.
    interval_s = (watchdog_usec / 1_000_000) / 2.0
    log.info(
        "systemd_watchdog: heartbeat every %.2fs (WATCHDOG_USEC=%d)",
        interval_s,
        watchdog_usec,
    )

    while True:
        await asyncio.sleep(interval_s)
        try:
            _sd_notify("WATCHDOG=1")
        except Exception:
            log.exception("systemd_watchdog: sd_notify failed; will retry next tick")


# ── Bounded domain routers ────────────────────────────────────────────────────

# External browser ingress is opt-in. A valid explicit HTTPS origin, Access
# issuer/audience, and the runtime kill switch are all required for admission.
_BROWSER_ACCESS_VALIDATOR = CloudflareAccessValidator(
    issuer=os.environ.get("DASHBOARD_CLOUDFLARE_ACCESS_ISSUER"),
    audience=os.environ.get("DASHBOARD_CLOUDFLARE_ACCESS_AUDIENCE"),
    enabled=True,
)
app.state.browser_access_validator = _BROWSER_ACCESS_VALIDATOR

app.include_router(_dispatch_router.router)
_dispatch_router.set_replay_function(_claim_envelope_once)
app.include_router(_credentials_router.router)
app.include_router(_remediation_router.router)
app.include_router(_providers_router.router)  # shared provider registry (issue #810)
app.include_router(_linear_router.router)
app.include_router(_linear_webhook_router.router)
app.include_router(_push_router.router)
app.include_router(admin_router.router)
app.include_router(auth_router.router)
app.include_router(_auth_webauthn_router.router)
app.include_router(_health_router.router)
app.include_router(_metrics_router.router)
app.include_router(_prometheus_metrics_router.router)

# Batch-2 extracted routers (epic #159)
app.include_router(_system_router.router)
app.include_router(_web_vitals_router.router)
app.include_router(_events_router.router)  # issue #863 fleet event log
app.include_router(_client_errors_router.router)  # issue #1292 client error beacon
app.include_router(_usage_metrics_router.router)  # issue #1302 usage metrics and page tracking
app.include_router(_escalation_router.router)
app.include_router(_fleet_router.router)
app.include_router(_fleet_run_token_router.router)
app.include_router(_run_jwt_router.router)
app.include_router(_github_app_token_router.router)
app.include_router(_queue_router.router)
app.include_router(_queue_diagnostics_router.router)
app.include_router(_runners_router.router)
app.include_router(_runner_groups_router.router)
app.include_router(_runner_diagnostics_router.router)
app.include_router(_runs_workflows_router.router)
app.include_router(_workflow_stats_router.router)  # issue #1735
app.include_router(_assistant_router.router)
app.include_router(_code_requests_router.router)
app.include_router(_code_requests_board_router.router)
app.include_router(_code_requests_executor_router.router)
app.include_router(_code_request_plans_router.router)
app.include_router(_agent_profiles_router.router)
app.include_router(_deployment_router.router)
app.include_router(_reports_router.router)
app.include_router(_heavy_tests_router.router)
app.include_router(_assessments_router.router)
app.include_router(_orchestration_router.router)
app.include_router(_runner_audit_router.router)  # batch 3 extraction (issue #298)
app.include_router(_label_guidance_router.router)  # label routing guidance (issue #757)
app.include_router(_linear_sync_router.router)  # Linear read sync (issue #236)
app.include_router(_repos_router.router)  # issue #360
app.include_router(_diagnostics_router.router)  # issue #360
app.include_router(_autoscaler_pools_router.router)  # issue #755 tier-aware autoscaler
app.include_router(_orchestrator_api.router)  # Conductor admission gate (issue #1282)

# Fleet Staff Hub (epic #1192): named AI staff roles run as local CLI subprocesses.
from routers import staff as _staff_router  # noqa: E402
from routers import staff_barb as _staff_barb_router  # noqa: E402
from routers import staff_concerns as _staff_concerns_router  # noqa: E402
from routers import staff_dispatcher as _staff_dispatcher_router  # noqa: E402
from routers import staff_exclusions as _staff_exclusions_router  # noqa: E402
from routers import staff_export as _staff_export_router  # noqa: E402
from routers import staff_followup as _staff_followup_router  # noqa: E402
from routers import staff_groups as _staff_groups_router  # noqa: E402
from routers import staff_host_settings as _staff_host_settings_router  # noqa: E402
from routers import staff_inbox as _staff_inbox_router  # noqa: E402
from routers import staff_local_runs as _staff_local_runs_router  # noqa: E402
from routers import staff_outcomes as _staff_outcomes_router  # noqa: E402
from routers import staff_panels as _staff_panels_router  # noqa: E402
from routers import staff_proposals as _staff_proposals_router  # noqa: E402
from routers import staff_requests as _staff_requests_router  # noqa: E402
from routers import staff_review_arm as _staff_review_arm_router  # noqa: E402
from routers import staff_routing as _staff_routing_router  # noqa: E402
from routers import staff_schedule as _staff_schedule_router  # noqa: E402
from routers import staff_threads as _staff_threads_router  # noqa: E402
from routers import staff_threads_stream as _staff_threads_stream_router  # noqa: E402
from routers import staff_usage as _staff_usage_router  # noqa: E402
from routers import staff_v1 as _staff_v1_router  # noqa: E402
from routers import staff_work_items as _staff_work_items_router  # noqa: E402

app.include_router(_staff_v1_router.router)  # Versioned public staff API (issue #1312)
app.include_router(_staff_dispatcher_router.router, prefix="/api/v1/staff")
app.include_router(_staff_threads_router.router, prefix="/api/v1/staff")  # Conversation & threads API (issue #1306)
app.include_router(_staff_threads_stream_router.router, prefix="/api/v1/staff")  # SSE thread stream (#3705 follow-up)
app.include_router(_staff_export_router.router, prefix="/api/v1/staff")  # Thread export & retention (issue #1490)
app.include_router(_staff_groups_router.router, prefix="/api/v1/staff")  # Staff groups (issue #1339)
app.include_router(_staff_barb_router.router, prefix="/api/v1/staff")  # Barb authority status (issue #1800)
app.include_router(_staff_panels_router.router, prefix="/api/v1/staff")  # Expert panels (issue #1634)
app.include_router(_staff_routing_router.router, prefix="/api/v1/staff")  # Barb routing (#1315)
app.include_router(_staff_work_items_router.router, prefix="/api/v1/staff")  # Work-item ledger (issue #1316)
app.include_router(_staff_followup_router.router, prefix="/api/v1/staff")  # Barb follow-up engine (issue #1327)
app.include_router(_staff_proposals_router.router, prefix="/api/v1/staff")  # Action proposals API (issue #1323)
app.include_router(_staff_requests_router.router, prefix="/api/v1/staff")  # Work-request API (issue #1497)
app.include_router(_staff_inbox_router.router)  # Inbox and briefings (issue #1328)
app.include_router(_staff_inbox_router.v1_router)
app.include_router(_staff_router.router)
app.include_router(_barb_router.router)  # /barb/status, issue #5173
app.include_router(_staff_local_runs_router.router)
app.include_router(_staff_schedule_router.router)  # scheduler, holds, budgets (issue #1196)
app.include_router(_staff_review_arm_router.router)  # review-arm status (issue #4249)
app.include_router(_staff_schedule_router.v1_router)  # role schedule override (issue #1320)
app.include_router(_staff_exclusions_router.router, prefix="/api/staff")  # dispatch exclusions
app.include_router(_staff_exclusions_router.router, prefix="/api/v1/staff")
app.include_router(_staff_host_settings_router.router, prefix="/api/staff")  # host settings (#3101)
app.include_router(_staff_host_settings_router.router, prefix="/api/v1/staff")
app.include_router(_staff_usage_router.router)  # usage ledger (issue #1200)
app.include_router(_staff_outcomes_router.router, prefix="/api/v1/staff")  # outcome scorecard (issue #1517)
app.include_router(_staff_concerns_router.router, prefix="/api/v1/staff")  # concerns and escalation (#2237)
app.include_router(_delivery_metrics_router.router)  # delivery metrics (#2121)
from routers import staff_rd_barb as _staff_rd_barb_router  # noqa: E402
from routers import staff_role_self_test as _staff_role_self_test_router  # noqa: E402

app.include_router(_staff_rd_barb_router.router)  # rd-barb guidelines doc (#3065)
app.include_router(_staff_role_self_test_router.router)  # desk role dry-run self-test (#3847)
app.include_router(_library_router.router)  # Alexandria library (#2165)
from routers import vault as _vault_router  # noqa: E402

app.include_router(_vault_router.router)  # Secure storage vault (#2542)

app.include_router(_diagnostics_logs_router.router, prefix="/api/v1/diagnostics")

# Fleet Coordination API (epic #1192, issue #1229): sessions, messages, claims, briefing.
from routers import coordination as _coordination_router  # noqa: E402

# The claims read-model router (#4596) is nested inside the coordination router; a second
# app.include_router would double-register its routes.
app.include_router(_coordination_router.router)

import lane_exit as _lane_exit_router  # noqa: E402

app.include_router(_lane_exit_router.router)  # lane-exit coalescing and work leases (#4917)

from routers import auto_arm as _auto_arm_router  # noqa: E402
from routers import ejection as _ejection_router  # noqa: E402

app.include_router(_auto_arm_router.router)  # event-driven auto-arm (#4919)
app.include_router(_ejection_router.router)  # merge_group ejection responder (#4920)

from routers import claims_mirror as _claims_mirror_router  # noqa: E402
from routers import fleet_friction as _fleet_friction_router  # noqa: E402

app.include_router(_fleet_friction_router.router)  # friction ledger + owner questions

from routers import path_leases as _path_leases_router  # noqa: E402

app.include_router(_path_leases_router.router)  # TTL path/issue leases (#3931 S1)

from routers import agent_inbox as _agent_inbox_router  # noqa: E402

app.include_router(_agent_inbox_router.router)  # per-agent inbox + ack + overdue (#3931 S3)

from routers import flow_metrics as _flow_metrics_router  # noqa: E402

app.include_router(_flow_metrics_router.router)  # PD-4 flow metrics (#3818)

from routers import staff_review_metrics as _staff_review_metrics_router  # noqa: E402

app.include_router(_staff_review_metrics_router.router)  # review-flow metrics decision gate (#4250)

from routers import staff_dispatch_sessions as _staff_dispatch_sessions_router  # noqa: E402

app.include_router(_staff_dispatch_sessions_router.router, prefix="/api/v1/staff")

from routers import fleet_brief as _fleet_brief_router  # noqa: E402
from routers import kanban_github as _kanban_github_router  # noqa: E402

app.include_router(_fleet_brief_router.router)  # cached fleet board (issue #3314)
app.include_router(_kanban_github_router.router)  # kanban GitHub ingestion (#4319)

from routers import kanban as _kanban_router  # noqa: E402

app.include_router(_kanban_router.router)  # kanban board projection (#4317, #4321)

from routers import fleet_state_audit_route as _fleet_state_audit_router  # noqa: E402

app.include_router(_fleet_state_audit_router.router)  # Barb state audit (#3640)

from routers import fleet_productivity_pull as _fleet_productivity_pull_router  # noqa: E402

app.include_router(_fleet_productivity_pull_router.router)  # 5 PM productivity pull (issue #3641)

from routers import staff_playbooks as _staff_playbooks_router  # noqa: E402

app.include_router(_staff_playbooks_router.router)  # playbooks list/render/assign (issue #3488)

from routers import staff_presentation_prefs as _staff_presentation_prefs_router  # noqa: E402

app.include_router(_staff_presentation_prefs_router.router)  # personal presentation preferences (issue #3495)

from routers import overload as _fleet_overload_router  # noqa: E402

app.include_router(_fleet_overload_router.router)  # per-repo overload detection (issue #3293 slice 1)

from routers import directives_drain as _directives_drain_router  # noqa: E402

app.include_router(_directives_drain_router.router)  # operator drain-mode gate (#3915 slice 1)

from routers import agent_bus as _agent_bus_router  # noqa: E402

app.include_router(_agent_bus_router.router)

from routers import activity as _activity_router  # noqa: E402
from routers import memory_v1 as _memory_v1_router  # noqa: E402

app.include_router(_memory_v1_router.router)
app.include_router(_activity_router.router)

# Projects tab (issue #1199): per-repo charter, status and steward runs.
from routers import projects as _projects_router  # noqa: E402

app.include_router(_projects_router.router)

# Fleet Coordination API priorities (issue #1227): board meetings, portfolios, directives.
from routers import priorities as _priorities_router  # noqa: E402

app.include_router(_priorities_router.router)

# Board Proposals suggestion box (issue #1284, CR-7).
from routers import intake_proposals as _intake_proposals_router  # noqa: E402
from routers import proposals as _proposals_router  # noqa: E402

app.include_router(_proposals_router.router)
app.include_router(_intake_proposals_router.router)

from routers import security_scan as _security_scan_router  # noqa: E402

app.include_router(_security_scan_router.router)  # fleet security scanner (epic #2566)

from routers import voice as _voice_router  # noqa: E402

app.include_router(_voice_router.router)  # local Whisper voice-to-text (epic #2591)
from routers import metrics as _fleet_prometheus_router  # noqa: E402

app.include_router(_fleet_prometheus_router.router)  # lightweight Prometheus exporter (#2611)

# Issue #924 — structural auth perimeter. Registered BEFORE the session selector so
# that, in Starlette's outer→inner stack, session handling wraps this gate and
# request.session is populated by the time the perimeter resolves a principal.
# Every non-exempt /api/* route is now authenticated by default: a handler that
# forgets its own auth dependency can no longer ship an unauthenticated hole.
# Drain admission is registered first so the auth perimeter remains outside it
# in Starlette's middleware stack.
app.add_middleware(DrainAdmissionMiddleware, is_draining=lambda: _drain_mode)
app.add_middleware(BaseHTTPMiddleware, dispatch=auth_perimeter_check)
app.add_middleware(BrowserIngressMiddleware, enabled=True)

app.add_middleware(
    BrowserSessionMiddleware,
    secret_key=dashboard_config.SESSION_SECRET,
    session_cookie="dashboard_session",
    # Align with GitHub App refresh-token lifetime (~6 months); cookie is renewed
    # on each response while the server-side refresh token remains valid (#2075).
    max_age=int(os.environ.get("DASHBOARD_SESSION_MAX_AGE_SECONDS", str(86400 * 180))),
    same_site="strict",
    # Issue #930: Secure cookies are dropped by browsers on http:// origins, so
    # forcing https_only broke session auth on the documented HTTP-over-tailnet
    # deployment. Gate it on DASHBOARD_TLS so the default HTTP mode issues a
    # usable cookie and TLS deployments still get the Secure attribute.
    https_only=dashboard_config.TLS_ENABLED,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:8321",
        "http://127.0.0.1:8321",
        f"http://localhost:{os.environ.get('DASHBOARD_PORT', '8321')}",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Issue #350 / #4274 F-07: the single request-body limit. Registered here so it
# wraps auth, session and routing (inside CSRF and security headers): it rejects a
# declared oversize before routing and counts the bytes actually streamed.
app.add_middleware(MaxBodySizeMiddleware, default_limit=DEFAULT_MAX_BODY_SIZE)


@app.middleware("http")
async def _csrf_check(request, call_next):
    response = await csrf_check(request, call_next)
    if response.status_code == 403:
        from browser_origin import external_browser_request

        if external_browser_request(request):
            return JSONResponse({"error": "Request not permitted"}, status_code=403)
    return response


@app.middleware("http")
async def _add_security_headers(request, call_next):
    return await add_security_headers(request, call_next)


from staff.v1_envelope import StaffV1Middleware  # noqa: E402

app.add_middleware(StaffV1Middleware)

# Issue #2990: compress text responses (JS/CSS/HTML/JSON) for slow mobile links.
# Starlette's GZipMiddleware passes text/event-stream through unbuffered.
app.add_middleware(GZipMiddleware, minimum_size=1024)

# Validate Host before auth and routing. Public hostnames come from the same
# registry and explicit origin allowlist used by browser sign-in. The
# registry is loaded once (disk I/O); env-derived origins are re-read on
# every request so config set after this module's first import (tests
# monkeypatching origin env vars) still takes effect.
from trusted_hosts import IPv6AwareTrustedHostMiddleware, trusted_hosts_from_env  # noqa: E402

_trusted_hosts_registry = load_machine_registry()
app.add_middleware(
    IPv6AwareTrustedHostMiddleware,
    hosts_provider=lambda: trusted_hosts_from_env(registry=_trusted_hosts_registry),
)


# ─── Startup timestamp ───────────────────────────────────────────────────────
BOOT_TIME = time.time()
_setup_api_key()


# ─── Response cache ───────────────────────────────────────────────────────────
# The frontend polls every 10-15 s; without caching, each poll spawns dozens of
# `gh api` subprocesses that rapidly exhaust the 5 000 req/hr rate limit.
# TTL values are tuned to each endpoint's staleness tolerance.
#
#   runners / health  → 25 s   (runner state changes on job start/finish)
#   queue             → 20 s   (jobs drain fast; want near-real-time)
#   runs              → 30 s
#   stats             → 60 s   (aggregate counts; no need to be instant)
#   repos             → 120 s  (repo list / metadata changes rarely)
#   diagnose          → 60 s   (expensive multi-call; used for troubleshooting)
def _deployment_info() -> dict:
    """Return the deployed dashboard revision recorded by update-deployed.sh."""
    fallback = {
        "app": "runner-dashboard",
        "version": app.version,
        "git_sha": os.environ.get("DASHBOARD_GIT_SHA", "unknown"),
        "git_branch": os.environ.get("DASHBOARD_GIT_BRANCH", "unknown"),
        "source": "environment",
    }
    try:
        payload = json.loads(DEPLOYMENT_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return fallback
    if not isinstance(payload, dict):
        return fallback
    payload.setdefault("app", "runner-dashboard")
    payload.setdefault("version", app.version)
    payload.setdefault("source", "deployment-file")
    return payload


# ─── Fleet node config ───────────────────────────────────────────────────────
# Set MACHINE_ROLE=hub on the primary machine.
# Set FLEET_NODES to a comma-separated list of "name:http://tailscale-ip:8321"
# entries for every *other* machine in the fleet.  The hub always includes
# itself automatically — do not list it in FLEET_NODES.
#
# Example (in /etc/systemd/system/runner-dashboard.service on node-a):
#   Environment=MACHINE_ROLE=hub
#   Environment=FLEET_NODES=envy:http://100.x.x.x:8321,thinkpad:http://100.x.x.x:8321
MACHINE_ROLE = os.environ.get("MACHINE_ROLE", "node")
_fleet_raw = os.environ.get("FLEET_NODES", "")
FLEET_NODES.clear()
for _entry in _fleet_raw.split(","):
    _entry = _entry.strip()
    if not _entry:
        continue
    # Format: name:http://host:port  — the URL part begins after the first colon
    # but URLs also contain colons, so we require the URL to start with http
    _colon_idx = _entry.find(":http")
    if _colon_idx == -1:
        _colon_idx = _entry.find(":https")
    if _colon_idx > 0:
        _label = _entry[:_colon_idx].strip()
        _url = _entry[_colon_idx + 1 :].strip()
    elif ":" in _entry:
        _label, _, _url = _entry.partition(":")
        _label = _label.strip()
        _url = _url.strip()
    else:
        continue
    if _label and _url:
        try:
            validate_fleet_node_url(_url)
            FLEET_NODES[_label] = _url
        except ValueError as _e:
            log.warning("Skipping invalid FLEET_NODES entry %r: %s", _entry, _e)

# Federation autoconfig: when FLEET_NODES env is empty, derive peer URLs from
# machine_registry.yml. The registry already names every fleet machine plus
# its Tailscale node IPs and `dashboard_url`, so manually maintaining a second
# copy in systemd Environment= lines is redundant and historically forgotten
# (the cause of dashboards reporting "everything looks fine on my machine"
# while never querying peers). Each registry machine becomes a FLEET_NODES
# entry, except this host itself, when:
#   - the machine has a `dashboard_url`, OR
#   - the machine has at least one tailscale_nodes[].ip we can build a URL from
# Operators can still override individual entries by setting FLEET_NODES env.
_AUTODERIVE_FLEET = os.environ.get("AUTODERIVE_FLEET_NODES", "1").lower() not in {
    "0",
    "false",
    "no",
    "",
}
FLEET_NODES_SOURCE = "env" if FLEET_NODES else "empty"
if _AUTODERIVE_FLEET and not FLEET_NODES:
    try:
        from fleet_autoconfig import assert_valid_active_registry
        from machine_registry import load_machine_registry as _load_registry_for_fleet

        _registry = _load_registry_for_fleet()
        assert_valid_active_registry(_registry)
        _derived_nodes = derive_fleet_nodes_from_registry(
            _registry,
            display_name=os.environ.get("DISPLAY_NAME"),
            platform_node=platform.node(),
            runner_aliases=os.environ.get("RUNNER_ALIASES"),
        )
        for _name, _candidate_url in _derived_nodes.items():
            try:
                validate_fleet_node_url(_candidate_url)
                FLEET_NODES[_name] = _candidate_url
            except ValueError as _e:
                log.warning(
                    "Skipping derived FLEET_NODES entry %s=%s: %s",
                    _name,
                    _candidate_url,
                    _e,
                )
        if FLEET_NODES:
            FLEET_NODES_SOURCE = "registry"
            log.info(
                "FLEET_NODES auto-derived from registry: %s",
                ", ".join(FLEET_NODES.keys()),
            )
    except Exception as _exc:  # noqa: BLE001
        log.warning("FLEET_NODES auto-derive from registry failed: %s", _exc)

try:
    _topology_registry = load_machine_registry()
    from fleet_autoconfig import assert_fleet_identity_no_self_loop
    from fleet_hub_env_guard import assert_hub_url_env_matches_registry

    _hub_override_ok = os.environ.get("HUB_URL_REGISTRY_OVERRIDE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    assert_hub_url_env_matches_registry(
        _topology_registry,
        hub_url_env=os.environ.get("HUB_URL"),
        allow_registry_override=_hub_override_ok,
    )

    _fleet_identity = apply_fleet_identity_from_registry(
        _topology_registry,
        hub_url_env=os.environ.get("HUB_URL"),
        machine_role_env=os.environ.get("MACHINE_ROLE"),
        display_name=os.environ.get("DISPLAY_NAME"),
        platform_node=platform.node(),
        runner_aliases=os.environ.get("RUNNER_ALIASES"),
    )
    assert_fleet_identity_no_self_loop(
        _fleet_identity,
        _topology_registry,
        display_name=os.environ.get("DISPLAY_NAME"),
        platform_node=platform.node(),
        runner_aliases=os.environ.get("RUNNER_ALIASES"),
        local_port=int(os.environ.get("DASHBOARD_PORT", "8321")),
    )
    dashboard_config.apply_fleet_identity(_fleet_identity.machine_role, _fleet_identity.hub_url)
    MACHINE_ROLE = dashboard_config.MACHINE_ROLE
    HUB_URL = dashboard_config.HUB_URL
    if _fleet_identity.hub_machine_names:
        log.info(
            "Fleet hub from registry: %s (role=%s via %s, hub_url via %s)",
            ", ".join(_fleet_identity.hub_machine_names),
            MACHINE_ROLE,
            _fleet_identity.machine_role_source,
            _fleet_identity.hub_url_source,
        )
except RuntimeError as _exc:
    log.error("Fleet identity configuration invalid: %s", _exc)
    raise
except Exception as _exc:  # noqa: BLE001
    log.warning("Fleet identity derive from registry failed: %s", _exc)
    HUB_URL = os.environ.get("HUB_URL")
    if HUB_URL:
        HUB_URL = HUB_URL.rstrip("/")

# ─── Helpers ──────────────────────────────────────────────────────────────────


# Hub proxying lives in a SINGLE implementation: proxy_utils.proxy_to_hub, which
# strips sensitive caller headers (Authorization/Cookie/X-API-Key/X-CSRF-Token)
# and injects the intra-fleet HUB_FLEET_TOKEN instead. The previous server.py copy
# (issue #923) forwarded ALL caller headers verbatim except host/content-length,
# laundering operator credentials to the hub — a regression of the #347 class. It
# is deleted; these names are thin re-exports so existing call sites and DI wiring
# keep working without a second divergent implementation.
proxy_to_hub = _proxy_utils.proxy_to_hub
_should_proxy_fleet_to_hub = _proxy_utils.should_proxy_fleet_to_hub


async def run_cmd(
    cmd: list[str],
    timeout: int = HttpTimeout.GH_DISPATCH_S,
    cwd: Path | None = None,
) -> tuple[int, str, str]:
    """Run a shell command asynchronously."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(cwd) if cwd else None,
        )
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        return (
            proc.returncode if proc.returncode is not None else -1,
            stdout.decode("utf-8", errors="replace"),
            stderr.decode("utf-8", errors="replace"),
        )
    except (TimeoutError, asyncio.TimeoutError):  # noqa: UP041
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        with contextlib.suppress(ProcessLookupError):
            await proc.wait()
        return -1, "", "Command timed out"


# gh_api and gh_api_raw subprocess wrappers removed (issue #715).
# All GitHub API calls go through gh_utils.gh_api_admin (which delegates to
# gh_client for pooled httpx requests) or gh_client directly.
gh_api_admin = gh_utils.gh_api_admin


async def _expected_dashboard_version_from_hub() -> str | None:
    """Fetch the hub's expected dashboard VERSION when this node has a hub."""
    if MACHINE_ROLE != "node" or not HUB_URL:
        return None
    try:
        async with httpx.AsyncClient(timeout=HttpTimeout.HUB_VERSION_FETCH_S) as client:
            response = await client.get(f"{HUB_URL}/api/deployment/expected-version")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("hub expected-version fetch failed: %s", exc)
        return None
    expected = str(payload.get("expected") or "").strip()
    if not expected or expected == "unknown":
        return None
    return expected


async def _read_expected_dashboard_version() -> str:
    """Return the hub expected VERSION, falling back to this checkout."""
    return await _expected_dashboard_version_from_hub() or deployment_drift.read_expected_version(EXPECTED_VERSION_FILE)


def _node_deployment_info(node: dict) -> dict:
    """Return the deployment payload reported by a fleet node."""
    health = node.get("health") if isinstance(node.get("health"), dict) else {}
    deployment = health.get("deployment") if isinstance(health, dict) else {}
    if not isinstance(deployment, dict):
        deployment = {}
    payload = dict(deployment)
    payload.setdefault("app", "runner-dashboard")
    payload.setdefault("version", "unknown")
    payload.setdefault("git_sha", "unknown")
    payload.setdefault("git_branch", "unknown")
    return payload


def _machine_deployment_state(node: dict, expected_version: str) -> dict:
    """Build a per-machine deployment state record."""
    deployment = _node_deployment_info(node)
    status = deployment_drift.evaluate_drift(deployment, expected_version)
    _reg = node.get("registry")
    registry = _reg if isinstance(_reg, dict) else {}
    _h = node.get("health")
    health = _h if isinstance(_h, dict) else {}
    last_health_check = health.get("timestamp") or node.get("last_seen")
    last_rollback = None
    if isinstance(registry, dict):
        deployment_meta = registry.get("deployment")
        if isinstance(deployment_meta, dict):
            last_rollback = deployment_meta.get("last_rollback")
        if last_rollback is None:
            maintenance = registry.get("maintenance")
            if isinstance(maintenance, dict):
                last_rollback = maintenance.get("last_rollback")
    if not node.get("online"):
        rollout_state = "offline"
        rollout_label = "Offline"
        rollout_detail = node.get("offline_detail") or node.get("error") or "Node is offline."
    elif status.dirty:
        rollout_state = "dirty"
        rollout_label = "Dirty"
        rollout_detail = "Node is running a dirty checkout and needs a clean redeploy."
    elif status.drift:
        rollout_state = "drifted"
        rollout_label = "Drifting"
        rollout_detail = status.message
    elif node.get("offline_reason") == "resource_monitoring":
        rollout_state = "degraded"
        rollout_label = "Degraded"
        rollout_detail = node.get("offline_detail") or "Resource pressure is blocking the usual rollout cadence."
    elif status.current == "unknown":
        rollout_state = "unknown"
        rollout_label = "Unknown"
        rollout_detail = "Deployment metadata is missing, so the node's rollout state cannot be compared."
    else:
        rollout_state = "steady"
        rollout_label = "In sync"
        rollout_detail = status.message

    return {
        "name": node.get("name"),
        "display_name": registry.get("display_name") or node.get("name"),
        "role": registry.get("role") or node.get("role"),
        "online": bool(node.get("online")),
        "dashboard_reachable": bool(node.get("dashboard_reachable")),
        "desired_version": expected_version,
        "deployed_version": status.current,
        "drift_status": status.to_dict(),
        "rollout_state": rollout_state,
        "rollout_label": rollout_label,
        "rollout_detail": rollout_detail,
        "last_health_check": last_health_check,
        "last_rollback": last_rollback,
        "update_available": status.drift and not status.dirty,
    }


def _build_deployment_state(nodes: list[dict], expected_version: str) -> dict:
    """Summarize deployment state across the fleet."""
    deployment = _deployment_info()
    local_drift = deployment_drift.evaluate_drift(deployment, expected_version)
    machines = [_machine_deployment_state(node, expected_version) for node in nodes]
    attention_states = {"offline", "dirty", "drifted", "degraded", "unknown"}
    alerting = [machine for machine in machines if machine["rollout_state"] in attention_states]
    online = sum(1 for machine in machines if machine["online"])
    steady = sum(1 for machine in machines if machine["rollout_state"] == "steady")
    dirty = sum(1 for machine in machines if machine["rollout_state"] == "dirty")
    offline = sum(1 for machine in machines if machine["rollout_state"] == "offline")
    drifted = sum(1 for machine in machines if machine["rollout_state"] == "drifted")
    degraded = sum(1 for machine in machines if machine["rollout_state"] == "degraded")
    unknown = sum(1 for machine in machines if machine["rollout_state"] == "unknown")
    if not machines:
        rollout_status = "unknown"
    elif dirty:
        rollout_status = "blocked"
    elif offline or degraded:
        rollout_status = "degraded"
    elif drifted or unknown or alerting:
        rollout_status = "attention"
    else:
        rollout_status = "stable"
    summary = (
        f"{steady}/{len(machines)} machines are on {expected_version}"
        if machines
        else "No fleet machines reported deployment metadata."
    )
    if alerting:
        summary += f" {offline} offline, {drifted} drifting, {dirty} dirty, {degraded} degraded, {unknown} unknown."
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "deployment": deployment,
        "expected_version": expected_version,
        "drift": local_drift.to_dict(),
        "rollout_state": {
            "status": rollout_status,
            "summary": summary,
            "machines_total": len(machines),
            "machines_online": online,
            "machines_steady": steady,
            "machines_dirty": dirty,
            "machines_offline": offline,
            "machines_drifting": drifted,
            "machines_degraded": degraded,
            "machines_unknown": unknown,
            "machines_attention": len(alerting),
        },
        "machines": machines,
    }


# _get_recent_org_repos and _fetch_repo_runs extracted to workflows/run_enrichment.py (#719)


async def _github_search_total(query: str) -> int:
    """Return the GitHub Search API total_count for a query."""
    code, stdout, _ = await run_cmd(
        ["gh", "api", f"search/issues?q={query}&per_page=1"],
        timeout=15,
    )
    if code != 0:
        return 0
    try:
        return int(json.loads(stdout).get("total_count", 0))
    except (json.JSONDecodeError, TypeError, ValueError):
        return 0


# _fetch_run_jobs, _fetch_failed_log_excerpt, _repo_name_from_run extracted to
# workflows/run_enrichment.py (#719)


# _normalize_repository_input was an unused body-identical twin of the copies in
# routers/assistant.py and routers/remediation.py (the modules that actually call
# it). server.py never referenced its own copy, so it was removed for issue #941.

# _machine_name_from_runner_name, _placement_from_jobs, _enrich_run_with_job_placement
# extracted to workflows/run_enrichment.py (#719)


def _classify_node_offline(exc: Exception | None = None, *, status_code: int | None = None) -> dict:
    """Classify why a fleet node is not fully reachable.

    Uses typed exception checks (httpx exception hierarchy and OSError.errno)
    rather than fragile substring matching on str(exc).
    """
    if status_code is not None:
        return {
            "offline_reason": "dashboard_unhealthy",
            "offline_detail": f"Dashboard returned HTTP {status_code}",
        }
    if isinstance(exc, httpx.TimeoutException):
        return {
            "offline_reason": "computer_offline",
            "offline_detail": "Dashboard host timed out over the fleet network.",
        }
    if isinstance(exc, httpx.ConnectError):
        cause = exc.__cause__ or exc
        os_error = cause if isinstance(cause, OSError) else None
        if os_error and os_error.errno == errno.ECONNREFUSED:
            return {
                "offline_reason": "wsl_connection_lost",
                "offline_detail": (
                    "Host is reachable, but the dashboard port refused the connection. "
                    "WSL, systemd, or the dashboard service is likely stopped."
                ),
            }
        if os_error and os_error.errno in {
            errno.ENETUNREACH,
            errno.EHOSTUNREACH,
            errno.ECONNRESET,
        }:
            return {
                "offline_reason": "computer_offline",
                "offline_detail": "Fleet network could not reach the computer.",
            }
        return {
            "offline_reason": "wsl_connection_lost",
            "offline_detail": "Dashboard port refused the connection.",
        }
    return {
        "offline_reason": "unknown",
        "offline_detail": str(exc) if exc else "Dashboard node is unreachable.",
    }


def _resource_offline_reason(system: dict) -> dict | None:
    """Return a resource-monitor reason when local metrics indicate throttling."""
    cpu = system.get("cpu") or {}
    memory = system.get("memory") or {}
    disk = system.get("disk") or {}
    pressure = []
    if (cpu.get("percent_1m_avg") or cpu.get("percent") or 0) >= ResourceThreshold.CPU_HARD_STOP_PERCENT:
        pressure.append(f"CPU >= {ResourceThreshold.CPU_HARD_STOP_PERCENT:g}%")
    if (memory.get("percent") or 0) >= ResourceThreshold.MEMORY_CRITICAL_PERCENT:
        pressure.append(f"memory >= {ResourceThreshold.MEMORY_CRITICAL_PERCENT:g}%")
    host_vol = system.get("host_volume") or disk.get("host_volume") or {}
    if host_vol.get("status") == "critical" or host_vol.get("scheduling_inhibited"):
        pressure.append("host volume disk critical (scheduling inhibited)")
    if (disk.get("pressure") or {}).get("status") == "critical":
        pressure.append("disk pressure critical")
    elif (disk.get("percent") or 0) >= ResourceThreshold.DISK_HARD_STOP_PERCENT:
        pressure.append(f"disk >= {ResourceThreshold.DISK_HARD_STOP_PERCENT:g}%")
    if not pressure:
        return None
    return {
        "offline_reason": "resource_monitoring",
        "offline_detail": "Resource pressure detected: " + ", ".join(pressure),
    }


def _node_visibility_snapshot(node: dict) -> dict:
    """Summarize how much useful telemetry a node currently exposes."""
    online = bool(node.get("online"))
    dashboard_reachable = node.get("dashboard_reachable") is not False
    has_system_metrics = bool(node.get("system"))
    resource_pressure = node.get("offline_reason") == "resource_monitoring"

    if resource_pressure:
        return {
            "visibility_state": "degraded",
            "visibility_label": "Degraded",
            "visibility_tone": "yellow",
            "visibility_detail": node.get("offline_detail") or "Resource pressure is high enough to warrant attention.",
        }

    if online and dashboard_reachable and has_system_metrics:
        return {
            "visibility_state": "full_telemetry",
            "visibility_label": "Full telemetry",
            "visibility_tone": "green",
            "visibility_detail": ("Runner status and system metrics are both available."),
        }

    if online:
        return {
            "visibility_state": "runners_only",
            "visibility_label": "Runners only",
            "visibility_tone": "orange",
            "visibility_detail": ("Runner registrations are healthy, but dashboard telemetry is unavailable."),
        }

    if dashboard_reachable:
        return {
            "visibility_state": "dashboard_only",
            "visibility_label": "Dashboard only",
            "visibility_tone": "blue",
            "visibility_detail": ("Dashboard is reachable, but runner registrations are offline."),
        }

    return {
        "visibility_state": "offline",
        "visibility_label": "Offline",
        "visibility_tone": "red",
        "visibility_detail": node.get("offline_detail") or node.get("error") or "No live telemetry from this machine.",
    }


# runner_svc_path, run_runner_svc, runner_num_from_id, _runner_limit,
# _runner_sort_key, get_runner_service_name extracted to runners/service_control.py (#719)


DEFAULT_RUNNER_SCHEDULE = {
    "enabled": True,
    "timezone": os.environ.get("RUNNER_SCHEDULE_TIMEZONE", "America/Los_Angeles"),
    "default_count": min(NUM_RUNNERS, int(os.environ.get("RUNNER_SCHEDULE_DEFAULT", str(NUM_RUNNERS)))),
    "max_count": min(NUM_RUNNERS, int(os.environ.get("RUNNER_SCHEDULE_MAX", str(NUM_RUNNERS)))),
    "schedules": [
        {
            "name": "always-on",
            "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
            "start": "00:00",
            "end": "23:59",
            "runners": NUM_RUNNERS,
        },
    ],
}


def _validate_hhmm(value: object) -> str:
    if not isinstance(value, str) or not re.match(r"^\d{2}:\d{2}$", value):
        raise ValueError("time values must use HH:MM format")
    hour, minute = [int(part) for part in value.split(":", 1)]
    if hour > 23 or minute > 59:
        raise ValueError("time values must be valid HH:MM clock times")
    return value


def _sanitize_runner_schedule(
    config: dict,
    *,
    hostname: str | None = None,
    aliases: list[str] | None = None,
) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(config, dict):
        raise ValueError("schedule config must be an object")
    host = hostname if hostname is not None else HOSTNAME
    host_aliases = aliases if aliases is not None else RUNNER_ALIASES
    days_allowed = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
    ceiling = runner_host_capacity.schedule_capacity_ceiling(host, host_aliases, _runner_limit())
    requested_max = int(config.get("max_count", ceiling))
    max_count = max(0, min(ceiling, requested_max))
    clamp_notices: list[str] = []
    if requested_max > ceiling:
        clamp_notices.append(f"max_count clamped from {requested_max} to {ceiling} (host cap)")
    requested_default = int(config.get("default_count", 1))
    default_count = max(0, min(max_count, requested_default))
    if requested_default > default_count:
        clamp_notices.append(f"default_count clamped from {requested_default} to {default_count}")
    sanitized: dict[str, Any] = {
        "enabled": bool(config.get("enabled", True)),
        "timezone": str(config.get("timezone") or "America/Los_Angeles"),
        "default_count": default_count,
        "max_count": max_count,
        "schedules": [],
    }
    if "resource_floor" in config:
        runner_host_capacity.validate_resource_floor(config.get("resource_floor"))
        floor = config.get("resource_floor")
        if isinstance(floor, dict):
            sanitized["resource_floor"] = json.loads(json.dumps(floor))
    schedules = config.get("schedules", [])
    if not isinstance(schedules, list):
        raise ValueError("schedules must be a list")
    for entry in schedules:
        if not isinstance(entry, dict):
            raise ValueError("each schedule entry must be an object")
        days = entry.get("days", [])
        if not isinstance(days, list) or not days:
            raise ValueError("each schedule entry needs at least one day")
        normalized_days = [str(day).lower() for day in days]
        if any(day not in days_allowed for day in normalized_days):
            raise ValueError("schedule days must be mon/tue/wed/thu/fri/sat/sun")
        requested_runners = int(entry.get("runners", 0))
        runners = max(0, min(max_count, requested_runners))
        if requested_runners > runners:
            name = str(entry.get("name") or "scheduled")
            clamp_notices.append(f"schedule {name!r} runners clamped from {requested_runners} to {runners}")
        sanitized["schedules"].append(
            {
                "name": str(entry.get("name") or "scheduled"),
                "days": normalized_days,
                "start": _validate_hhmm(entry.get("start")),
                "end": _validate_hhmm(entry.get("end")),
                "runners": runners,
            }
        )
    return sanitized, clamp_notices


def _validate_runner_schedule(config: dict) -> dict:
    sanitized, _ = _sanitize_runner_schedule(config)
    return sanitized


def _load_runner_schedule_config() -> dict:
    raw = config_schema.safe_read_json(RUNNER_SCHEDULE_CONFIG, DEFAULT_RUNNER_SCHEDULE)
    return _validate_runner_schedule(raw)


def _write_runner_schedule_config(config: dict) -> None:
    try:
        config_schema.validate_runner_schedule_config(config)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    config_schema.atomic_write_json(RUNNER_SCHEDULE_CONFIG, config)


def _sync_runner_scheduler_state(config: dict) -> dict:
    if not Path(RUNNER_SCHEDULER_BIN).exists():
        return {
            "available": False,
            "error": f"{RUNNER_SCHEDULER_BIN} is not installed",
            "config": config,
        }
    env = safe_subprocess_env()
    env["RUNNER_ROOT"] = str(RUNNER_BASE_DIR)
    env["RUNNER_SCHEDULE_CONFIG"] = str(RUNNER_SCHEDULE_CONFIG)
    env["RUNNER_SCHEDULER_STATE"] = str(RUNNER_SCHEDULER_STATE)
    from runner_target_contract import TARGET_OVERRIDE_PATH  # noqa: PLC0415

    env["RUNNER_TARGET_OVERRIDE"] = str(TARGET_OVERRIDE_PATH)
    try:
        result = subprocess.run(
            [sys.executable, RUNNER_SCHEDULER_BIN, "--dry-run", "--json"],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"available": False, "error": str(exc), "config": config}
    if result.returncode != 0:
        return {
            "available": True,
            "error": (result.stderr or result.stdout).strip()[:500],
            "config": config,
        }
    try:
        state = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {
            "available": True,
            "error": "scheduler returned invalid JSON",
            "config": config,
        }
    state["available"] = True
    from runner_target_contract import load_target_override  # noqa: PLC0415

    override = load_target_override()
    if override:
        state["target_override"] = override
    return state


def _unit_active_sync(unit: str) -> bool:
    if os.name == "nt":
        return False
    try:
        result = subprocess.run(
            [SYSTEMCTL_BIN, "is-active", "--quiet", unit],
            timeout=5,
            check=False,
            env=safe_subprocess_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _build_runner_capacity_snapshot() -> dict:
    config_error = None
    try:
        config = _load_runner_schedule_config()
        state = _sync_runner_scheduler_state(config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        config = _validate_runner_schedule(DEFAULT_RUNNER_SCHEDULE)
        config_error = str(exc)
        state = {
            "available": Path(RUNNER_SCHEDULER_BIN).exists(),
            "error": f"schedule config invalid: {config_error}",
            "config": config,
        }
    timer_states: dict[str, str] = {}
    for unit in ("runner-scheduler.timer", "runner-cleanup.timer"):
        timer_states[unit] = "active" if _unit_active_sync(unit) else "inactive"
    hard_cap = runner_host_capacity.host_runner_hard_cap(HOSTNAME, RUNNER_ALIASES)
    local_units = tuple(sorted(path.name for path in RUNNER_BASE_DIR.glob("runner-*") if path.is_dir()))
    snapshot = {
        "machine": HOSTNAME,
        "aliases": RUNNER_ALIASES,
        "configured_runners": config["default_count"],
        "default_runners": config["default_count"],
        "installed_runners": len(local_units),
        "max_runners": config["max_count"],
        "host_runner_limit": _runner_limit(),
        "host_runner_hard_cap": hard_cap,
        "schedule_config_drift": runner_host_capacity.schedule_config_drift(
            config,
            hostname=HOSTNAME,
            aliases=RUNNER_ALIASES,
            live_path=RUNNER_SCHEDULE_CONFIG,
            repo_root=REPO_ROOT,
        ),
        "config_path": str(RUNNER_SCHEDULE_CONFIG),
        "state_path": str(RUNNER_SCHEDULER_STATE),
        "timers": timer_states,
        "schedule": config,
        "state": state,
    }
    return runner_capacity_sources.attach_extra_runner_sources(
        snapshot,
        runner_capacity_sources.collect_extra_runner_sources(),
        local_units=local_units,
    )


def get_runner_capacity_snapshot() -> dict:
    """Return the runner-capacity snapshot, cached for ``CacheTtl.RUNNER_CAPACITY_S``.

    This snapshot is embedded in every ``/api/system`` and ``/api/fleet/status``
    response. Building it forks the runner-scheduler binary plus two
    ``systemctl is-active`` calls (~2-3 s of blocking subprocess work on a busy
    WSL host), which dominated endpoint latency and pushed
    ``/api/fleet/status`` past its 15 s budget (HTTP 504). The schedule/timer
    state changes on the order of minutes, so a short TTL keeps the panel
    effectively live while collapsing the per-poll fork cost to near zero.
    """
    cached = _cache_get("runner_capacity", float(CacheTtl.RUNNER_CAPACITY_S))
    if cached is not None:
        return cached
    snapshot = _build_runner_capacity_snapshot()
    _cache_set("runner_capacity", snapshot)
    return snapshot


# _windows_path_to_wsl, _dedupe_paths, _candidate_wslconfig_paths,
# _resolve_powershell_executable extracted to platform_utils/wsl_paths.py (#718)


# _parse_vm_idle_timeout, _inspect_wslconfig, _parse_task_action, _probe_detail,
# _detect_legacy_keepalive, _inspect_systemd_keepalive, _inspect_windows_keepalive
# extracted to diagnostics/keepalive_inspector.py (#718)


async def _watchdog_status_impl() -> dict:
    """Aggregate the WSL keepalive / startup validation state."""
    cached = _cache_get("watchdog", float(CacheTtl.WATCHDOG_S))
    if cached is not None:
        return cached

    wslconfig, systemd, windows = await asyncio.gather(
        asyncio.to_thread(_inspect_wslconfig),
        _inspect_systemd_keepalive(),
        _inspect_windows_keepalive(),
    )

    checks = [
        {
            "machine": HOSTNAME,
            "layer": ".wslconfig",
            "status": wslconfig["status"],
            "detail": _probe_detail(wslconfig, ".wslconfig status unavailable."),
        },
        {
            "machine": HOSTNAME,
            "layer": "systemd keepalive",
            "status": systemd["status"],
            "detail": _probe_detail(systemd, "systemd keepalive status unavailable."),
        },
        {
            "machine": HOSTNAME,
            "layer": "Windows scheduled task",
            "status": windows["status"],
            "detail": _probe_detail(windows, "Windows scheduled task status unavailable."),
        },
    ]
    issue_details = [check for check in checks if check["status"] not in {"healthy", "unsupported"}]
    issues: list[str] = []
    for check in issue_details:
        issues.append(f"{check['machine']} {check['layer']} ({check['status']}): {check['detail']}")

    for check in (wslconfig, systemd, windows):
        if check["status"] not in {"healthy", "unsupported"}:
            check["machine"] = HOSTNAME

    if wslconfig["status"] == "healthy" and systemd["status"] == "healthy" and windows["status"] == "healthy":
        overall = "healthy"
        summary = f"{HOSTNAME}: all WSL keepalive layers are in place."
    elif all(check["status"] in {"missing", "unknown", "unsupported"} for check in (wslconfig, systemd, windows)):
        overall = "unknown"
        summary = f"{HOSTNAME}: WSL keepalive status could not be fully verified."
    elif not issue_details:
        overall = "healthy"
        summary = f"{HOSTNAME}: WSL keepalive checks are healthy or unsupported."
    else:
        overall = "degraded"
        summary = f"{HOSTNAME}: {len(issue_details)} WSL keepalive check(s) need attention."

    result = {
        "status": overall,
        "summary": summary,
        "hostname": HOSTNAME,
        "machine": HOSTNAME,
        "timestamp": datetime.now(UTC).isoformat(),
        "checks": checks,
        "wslconfig": wslconfig,
        "systemd_keepalive": systemd,
        "windows_task": windows,
        "legacy_vbs_detected": windows.get("legacy_vbs_detected", False),
        "issues": issues,
        "issue_details": issue_details,
        "affected_machines": [HOSTNAME] if issues else [],
        "detail": "; ".join(issue for issue in issues if issue),
    }
    _cache_set("watchdog", result)
    return result


# ─── System Metrics ──────────────────────────────────────────────────────────


_FLEET_NODES_CACHE_TTL_S = 10.0


def _fleet_node_schema_status(system: dict) -> str:
    """Classify remote telemetry shape so stale deployments are visible."""
    if not system:
        return "missing"
    memory = system.get("memory")
    disk = system.get("disk")
    if not isinstance(memory, dict) or not isinstance(disk, dict):
        return "legacy"
    if isinstance(memory.get("host"), dict) and isinstance(disk.get("storage_devices"), list):
        return "current"
    return "legacy"


async def _collect_live_fleet_nodes() -> list[dict]:
    """Collect the live fleet node payload before registry metadata is merged."""

    async def fetch_node(name: str, url: str) -> dict:
        try:
            async with httpx.AsyncClient(timeout=HttpTimeout.PROXY_NODE_SYSTEM_S) as client:
                # Explicit annotation: mypy cannot infer the element types of an
                # `asyncio.gather(..., return_exceptions=True)` unpack on its own
                # (each element is a Response or a raised exception). gather with
                # a fixed arg count is typed to return a tuple.
                gathered: tuple[
                    httpx.Response | BaseException,
                    httpx.Response | BaseException,
                ] = await asyncio.gather(
                    read_peer(lambda: client.get(f"{url}/api/system"), budget_s=HttpTimeout.PROXY_NODE_SYSTEM_S),
                    read_peer(lambda: client.get(f"{url}/api/health"), budget_s=HttpTimeout.PROXY_NODE_SYSTEM_S),
                    return_exceptions=True,
                )
                sys_result, health_result = gathered
            sys_r = sys_result if isinstance(sys_result, httpx.Response) else None
            health_r = health_result if isinstance(health_result, httpx.Response) else None
            system_error = sys_result if isinstance(sys_result, Exception) else None
            health_error = health_result if isinstance(health_result, Exception) else None
            if health_r is None:
                reason = _classify_node_offline(health_error or system_error)
                return {
                    "name": name,
                    "url": url,
                    "online": False,
                    "dashboard_reachable": False,
                    "is_local": False,
                    "role": "node",
                    "system": {},
                    "health": {},
                    "last_seen": None,
                    "error": reason["offline_detail"],
                    **reason,
                }
            if sys_r is None and health_r.status_code == 200:
                health = health_r.json()
                reason = _classify_node_offline(system_error)
                return {
                    "name": name,
                    "url": url,
                    "online": True,
                    "dashboard_reachable": True,
                    "is_local": False,
                    "role": "node",
                    "system": {},
                    "health": health,
                    "deployment": health.get("deployment", {}),
                    "dashboard_version": (health.get("deployment") or {}).get("version"),
                    "telemetry_schema": "missing",
                    "last_seen": datetime.now(UTC).isoformat(),
                    "error": f"System metrics unavailable: {reason['offline_detail']}",
                    "offline_reason": "metrics_unavailable",
                    "offline_detail": (
                        f"Dashboard health is reachable, but /api/system failed: {reason['offline_detail']}"
                    ),
                }
            if sys_r is None or sys_r.status_code != 200 or health_r.status_code != 200:
                status_code = (
                    sys_r.status_code if sys_r is not None and sys_r.status_code != 200 else health_r.status_code
                )
                reason = _classify_node_offline(status_code=status_code)
                system = sys_r.json() if sys_r is not None and sys_r.status_code == 200 else {}
                health = health_r.json() if health_r.status_code == 200 else {}
                return {
                    "name": name,
                    "url": url,
                    "online": False,
                    "dashboard_reachable": True,
                    "is_local": False,
                    "role": "node",
                    "system": system,
                    "health": health,
                    "deployment": health.get("deployment", {}),
                    "dashboard_version": (health.get("deployment") or {}).get("version"),
                    "telemetry_schema": _fleet_node_schema_status(system),
                    "last_seen": None,
                    "error": reason["offline_detail"],
                    **reason,
                }
            system = sys_r.json()
            health = health_r.json()
            resource_reason = _resource_offline_reason(system)
            return {
                "name": name,
                "url": url,
                "online": True,
                "dashboard_reachable": True,
                "is_local": False,
                "role": "node",
                "system": system,
                "hardware_specs": system.get("hardware_specs", {}),
                "workload_capacity": system.get("workload_capacity", {}),
                "health": health,
                "deployment": health.get("deployment", {}),
                "dashboard_version": (health.get("deployment") or {}).get("version"),
                "telemetry_schema": _fleet_node_schema_status(system),
                "last_seen": datetime.now(UTC).isoformat(),
                "error": None,
                "offline_reason": (resource_reason["offline_reason"] if resource_reason else None),
                "offline_detail": (resource_reason["offline_detail"] if resource_reason else None),
            }
        except Exception as exc:  # noqa: BLE001
            reason = _classify_node_offline(exc)
            return {
                "name": name,
                "url": url,
                "online": False,
                "dashboard_reachable": False,
                "is_local": False,
                "role": "node",
                "system": {},
                "health": {},
                "last_seen": None,
                "error": reason["offline_detail"],
                **reason,
            }

    async def collect_local() -> dict:
        local_sys, local_health = await asyncio.gather(
            _system_router.get_system_metrics(),
            _health_router._health_impl(),
        )
        local_resource_reason = _resource_offline_reason(local_sys)
        return {
            "name": HOSTNAME,
            "url": f"http://localhost:{PORT}",
            "online": True,
            "dashboard_reachable": True,
            "is_local": True,
            "role": MACHINE_ROLE,
            "system": local_sys,
            "hardware_specs": local_sys.get("hardware_specs", {}),
            "workload_capacity": local_sys.get("workload_capacity", {}),
            "health": local_health,
            "deployment": local_health.get("deployment", {}),
            "dashboard_version": (local_health.get("deployment") or {}).get("version"),
            "telemetry_schema": _fleet_node_schema_status(local_sys),
            "last_seen": datetime.now(UTC).isoformat(),
            "error": None,
            "offline_reason": (local_resource_reason["offline_reason"] if local_resource_reason else None),
            "offline_detail": (local_resource_reason["offline_detail"] if local_resource_reason else None),
        }

    gathered = await asyncio.gather(
        collect_local(),
        *[fetch_node(name, url) for name, url in FLEET_NODES.items()],
    )
    local_node = gathered[0]
    remote_nodes = list(gathered[1:])
    return [local_node, *remote_nodes]


# Deployment routes extracted to routers/deployment.py and registered via app.include_router (issue #357).


@app.get("/api/local-apps")
async def get_local_apps(request: Request) -> dict:
    """Report local tool deployment, drift, service state, and health."""
    cached = _cache_get("local_apps", float(CacheTtl.LOCAL_APPS_S))
    if cached is not None:
        return cached

    data = await asyncio.to_thread(collect_local_apps)
    _cache_set("local_apps", data)
    return data


@app.get("/api/watchdog")
async def get_watchdog_status(request: Request):
    """Report the WSL keepalive and startup validation state."""
    return await _watchdog_status_impl()


# Runner routes extracted to routers/fleet.py and registered via app.include_router.
# Runs and workflow routes extracted to routers/runs_workflows.py and registered via app.include_router.


async def _fleet_control_local(action: str) -> dict:
    """Scale runners on this machine only."""
    from runner_inventory import fetch_org_runners  # noqa: PLC0415

    data = await fetch_org_runners(gh_api_admin, ORG)
    runners = data.get("runners", [])
    results = []

    log.info("Local runner control on %s: %s", HOSTNAME, action)

    if action == "all-up":
        for i in range(1, _runner_limit() + 1):
            svc = runner_svc_path(i)
            if svc.exists():
                code, _, _ = await run_runner_svc(i, "start")
                results.append({"runner": i, "action": "start", "success": code == 0})

    elif action == "all-down":
        for i in range(1, _runner_limit() + 1):
            svc = runner_svc_path(i)
            if svc.exists():
                code, _, _ = await run_runner_svc(i, "stop")
                results.append({"runner": i, "action": "stop", "success": code == 0})

    elif action == "up":
        online_nums = set()
        for r in runners:
            if r["status"] == "online":
                num = runner_num_from_id(r["id"], runners)
                if num:
                    online_nums.add(num)
        for i in range(1, _runner_limit() + 1):
            if i not in online_nums:
                svc = runner_svc_path(i)
                if svc.exists():
                    code, _, _ = await run_runner_svc(i, "start")
                    results.append(
                        {
                            "runner": i,
                            "action": "start",
                            "success": code == 0,
                        }
                    )
                    break

    elif action == "down":
        idle_runners = []
        for r in runners:
            if r["status"] == "online" and not r.get("busy"):
                num = runner_num_from_id(r["id"], runners)
                if num:
                    idle_runners.append(num)
        if idle_runners:
            target = max(idle_runners)
            svc = runner_svc_path(target)
            if svc.exists():
                code, _, _ = await run_runner_svc(target, "stop")
                results.append(
                    {
                        "runner": target,
                        "action": "stop",
                        "success": code == 0,
                    }
                )
        else:
            raise HTTPException(status_code=400, detail="No idle runners to stop")
    else:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    return {"machine": HOSTNAME, "action": action, "results": results}


async def _remote_fleet_control(name: str, url: str, action: str) -> dict:
    """Ask a node dashboard to apply a runner action locally.

    Sends the shared hub -> node headers (fleet bearer token when configured,
    plus the CSRF sentinel); without them the node rejects the POST (#4274 F-05).
    """
    from staff.fleet import fleet_headers  # noqa: PLC0415

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(f"{url}/api/fleet/control/{action}?local=1", headers=fleet_headers())
        if resp.status_code != 200:
            return {
                "machine": name,
                "url": url,
                "success": False,
                "status_code": resp.status_code,
                "error": resp.text[:500],
            }
        data = resp.json()
        return {
            "machine": name,
            "url": url,
            "success": True,
            "result": data,
        }
    except Exception as exc:  # noqa: BLE001 - remote nodes may be offline
        return {"machine": name, "url": url, "success": False, "error": str(exc)}


# Fleet control/{action}, /fleet/schedule, /fleet/capacity routes extracted to
# routers/orchestration.py (issue #359). _fleet_control_local and
# _remote_fleet_control are kept here and injected via set_dependencies().


# Repository routes extracted to routers/repos.py and registered via app.include_router (issue #360).


# ─── PR Inventory API ────────────────────────────────────────────────────────


# PR routes extracted to routers/repos.py (issue #360).

# PR detail route extracted to routers/repos.py (issue #360).

# ─── Issue Inventory API ──────────────────────────────────────────────────────


# Issue inventory routes extracted to routers/repos.py (issue #360).

# CI test results route extracted to routers/repos.py (issue #360).

# CI test rerun route extracted to routers/repos.py (issue #360).

# Stats route extracted to routers/repos.py (issue #360).

# Usage monitoring route extracted to routers/repos.py (issue #360).

# ─── Job Queue API ───────────────────────────────────────────────────────────


# Queue management routes extracted to routers/queue.py and registered via app.include_router.


# ─── Fleet Node Aggregation API ──────────────────────────────────────────────


# Routes /api/fleet/nodes, /api/fleet/hardware extracted to routers/orchestration.py (issue #359).
# _get_fleet_nodes_impl kept here and injected via set_dependencies().


_fleet_nodes_flight_task: asyncio.Task[dict] | None = None
_fleet_nodes_flight_lock: asyncio.Lock | None = None


def _get_fleet_nodes_flight_lock() -> asyncio.Lock:
    global _fleet_nodes_flight_lock  # noqa: PLW0603
    if _fleet_nodes_flight_lock is None:
        _fleet_nodes_flight_lock = asyncio.Lock()
    return _fleet_nodes_flight_lock


async def _execute_get_fleet_nodes() -> dict:
    partial = False
    fleet_probe_error = None
    try:
        nodes = await _collect_live_fleet_nodes()
    except Exception as exc:  # noqa: BLE001
        log.exception("Fleet node collection failed; returning local degraded node: %s", exc)
        local_sys = await _system_router.get_system_metrics()
        local_health = await _health_router._health_impl()
        local_resource_reason = _resource_offline_reason(local_sys)
        nodes = [
            {
                "name": HOSTNAME,
                "url": f"http://localhost:{PORT}",
                "online": True,
                "dashboard_reachable": True,
                "is_local": True,
                "role": MACHINE_ROLE,
                "system": local_sys,
                "hardware_specs": local_sys.get("hardware_specs", {}),
                "workload_capacity": local_sys.get("workload_capacity", {}),
                "health": local_health,
                "deployment": local_health.get("deployment", {}),
                "dashboard_version": (local_health.get("deployment") or {}).get("version"),
                "telemetry_schema": _fleet_node_schema_status(local_sys),
                "last_seen": datetime.now(UTC).isoformat(),
                "error": None,
                "offline_reason": (local_resource_reason["offline_reason"] if local_resource_reason else None),
                "offline_detail": (local_resource_reason["offline_detail"] if local_resource_reason else None),
            }
        ]
        partial = True
        fleet_probe_error = str(exc)
    try:
        registry = load_machine_registry()
    except Exception as exc:  # noqa: BLE001
        log.exception("Machine registry load failed: %s", exc)
        registry = {"version": 1, "machines": []}
    nodes = merge_registry_with_live_nodes(nodes, registry)
    nodes = [{**node, **_node_visibility_snapshot(node)} for node in nodes]
    online = sum(1 for n in nodes if n["online"])
    total_runners = sum(n["health"].get("runners_registered", 0) for n in nodes)
    partial = partial or any(
        n.get("error") or n.get("offline_reason") == "timeout" for n in nodes if not n.get("is_local")
    )
    result = {
        "nodes": nodes,
        "count": len(nodes),
        "online_count": online,
        "total_runners": total_runners,
        "partial": partial,
        "degraded": partial,
        "fleet_probe_error": fleet_probe_error,
        "registry": {
            "path": str(BACKEND_DIR / "machine_registry.yml"),
            "version": registry.get("version", 1),
            "machines": len(registry.get("machines", [])),
        },
    }
    _cache_set("fleet_nodes", result)
    return result


async def _get_fleet_nodes_impl() -> dict:
    """Aggregate system metrics + health from all fleet nodes.

    Always includes this machine (no HTTP round-trip).  Remote nodes are
    queried concurrently over Tailscale using FLEET_NODES config.
    Offline nodes are included with online=False so the UI can show them.
    Single-flight coalescing ensures concurrent callers await one collection.
    """
    cached = _cache_get("fleet_nodes", _FLEET_NODES_CACHE_TTL_S)
    if cached is not None:
        return cached

    flight_lock = _get_fleet_nodes_flight_lock()
    async with flight_lock:
        cached = _cache_get("fleet_nodes", _FLEET_NODES_CACHE_TTL_S)
        if cached is not None:
            return cached

        global _fleet_nodes_flight_task  # noqa: PLW0603
        task = _fleet_nodes_flight_task
        if task is None or task.done():
            task = asyncio.create_task(_execute_get_fleet_nodes())
            _fleet_nodes_flight_task = task

            def _on_done(t: asyncio.Task) -> None:
                global _fleet_nodes_flight_task  # noqa: PLW0603
                if _fleet_nodes_flight_task is t:
                    _fleet_nodes_flight_task = None

            task.add_done_callback(_on_done)

    return await asyncio.shield(task)


# /api/fleet/nodes/{node_name}/system extracted to routers/orchestration.py (issue #359).


# ─── Request logging middleware ───────────────────────────────────────────────


@app.middleware("http")
async def log_requests(request: Request, call_next):
    start = time.time()
    response = await call_next(request)
    elapsed = round((time.time() - start) * 1000, 1)
    path = request.url.path
    status = response.status_code

    # Record usage metrics for /api/* endpoints (SC-G1 / issue #1302)
    if path.startswith("/api/") and not path.startswith("/api/usage"):
        _usage_metrics_router.get_usage_tracker().record_api_call(request.method, path)

    # Always log errors regardless of path — incident reconstruction requires them.
    is_error = status >= 400

    # High-volume paths are sampled at 1/10 to reduce noise without losing
    # visibility.  The filter list is configurable via dashboard_config.LOG_FILTER_PATHS
    # (env var LOG_FILTER_PATHS, comma-separated path prefixes).
    is_filtered = path.startswith(dashboard_config.LOG_FILTER_PATHS)

    if is_error or not is_filtered or random.random() < 0.1:
        # request_id is injected into the log record by RequestIdLogFilter;
        # include it explicitly in the message for plain-text log consumers.
        rid = getattr(request.state, "request_id", "-")
        log.info(
            "%s %s → %s (%sms) [rid=%s]",
            request.method,
            path,
            status,
            elapsed,
            rid,
        )
    return response


# Issue #331 / #3034 — request_id correlation middleware added last so
# Starlette inserts it at index 0 (outermost) of app.user_middleware.
app.add_middleware(RequestIdMiddleware)


# ─── Operator diagnostics ────────────────────────────────────────────────────
#
# /api/diagnostics surfaces the config-load and fleet-federation state that
# previously only appeared in journald. It's the canonical signal for "is this
# deployment wired up correctly" — used by `deploy/deploy-check.sh` after each
# deploy and by operators when the UI looks stale.
#
# Design contract:
#   - Always returns 200 even when subsystems are broken (so the endpoint
#     itself is a reliable diagnostic). Per-subsystem status is in the body.
#   - Reports point-in-time facts only. Doesn't trigger I/O the rest of the
#     app doesn't already do (no extra GitHub calls, no DB queries).
#   - Stable schema: adding fields is OK, removing or renaming is a breaking
#     change. The deploy-check.sh script and tests pin this schema.


def _diagnostics_payload() -> dict:
    """Build the /api/diagnostics body. Pure-ish — only safe local I/O."""
    from machine_registry import load_machine_registry, resolve_registry_source  # local import to avoid cycle

    # Registry load status
    registry_status: dict[str, object]
    registry_err: str | None = None
    machines_count = 0
    _registry_path, _registry_source = resolve_registry_source(None)
    try:
        _registry = load_machine_registry()
        machines_count = len(_registry.get("machines", []))
        registry_status = {
            "loaded": True,
            "machines": machines_count,
            "empty": machines_count == 0,
            "version": _registry.get("version"),
            "path": str(_registry_path),
            "source": _registry_source,
        }
    except Exception as exc:  # noqa: BLE001
        registry_err = str(exc)
        registry_status = {
            "loaded": False,
            "error": registry_err,
            "path": str(_registry_path),
            "source": _registry_source,
        }

    # Fleet federation status (config only — peer reachability is /api/fleet/nodes)
    fleet_status = {
        "source": FLEET_NODES_SOURCE,
        "node_count": len(FLEET_NODES),
        "nodes": sorted(FLEET_NODES.keys()),
        "machine_role": MACHINE_ROLE,
    }

    # Background-task leader status (the leader-lock fix from #666)
    leader_status = {
        "is_leader": _leader_lock_fd is not None,
        "lock_path": (getattr(_leader_lock_fd, "name", None) if _leader_lock_fd else None),
    }

    # Deployment metadata (mtime of key files + git sha if available)
    deploy_info: dict[str, object] = {}
    backend_dir = Path(__file__).resolve().parent
    for label, candidate in [
        ("server_py", backend_dir / "server.py"),
        ("machine_registry_yml", backend_dir / "machine_registry.yml"),
        ("autoscaler_py", backend_dir / "runner_autoscaler.py"),
    ]:
        try:
            stat = candidate.stat()
            deploy_info[label] = {
                "path": str(candidate),
                "mtime": datetime.fromtimestamp(stat.st_mtime, UTC).isoformat(),
                "size": stat.st_size,
            }
        except OSError:
            deploy_info[label] = {"path": str(candidate), "missing": True}

    # Cache utilization snapshot (best-effort — module may not expose stats)
    cache_status: dict[str, object] = {}
    try:
        from cache_utils import _cache  # type: ignore[attr-defined]

        cache_status = {
            "size": (getattr(_cache, "size", lambda: None)() if callable(getattr(_cache, "size", None)) else None),
            "default_ttl_seconds": getattr(_cache, "default_ttl", None),
        }
    except Exception:  # noqa: BLE001
        cache_status = {"available": False}

    # Quick database sharing violation check
    db_paths = [
        Path.home() / "actions-runners" / "dashboard" / "replay.db",
        Path.home() / "actions-runners" / "dashboard" / "push.db",
    ]
    db_sharing_violation = False
    violated_file = None
    for db_path in db_paths:
        if db_path.exists():
            try:
                # Try opening in append mode to check for sharing violations
                with open(db_path, "a"):
                    pass
            except PermissionError as exc:
                if getattr(exc, "winerror", None) == 32 or "sharing violation" in str(exc).lower():
                    db_sharing_violation = True
                    violated_file = str(db_path)
                    break
            except Exception:  # noqa: BLE001
                pass

    if db_sharing_violation:
        storage_handle_incident = {
            "detected": True,
            "error_code": "ERROR_SHARING_VIOLATION",
            "target_file": violated_file,
            "message": (
                "Storage handle conflict: SQLite database is locked by another process (ERROR_SHARING_VIOLATION)."
            ),
        }
    else:
        # Fallback to cached value which might have WSL VHDX sharing violation
        storage_handle_incident = (
            _diagnostics_router.get_cached_storage_handle_incident()
            if _diagnostics_router
            else {
                "detected": False,
                "error_code": None,
                "target_file": None,
                "message": None,
            }
        )

    wsl_vhdx_status = _diagnostics_router.get_cached_wsl_vhdx_status() if _diagnostics_router else []

    # Optional-integration availability for the standalone/no-fleet profile (#3180)
    integrations_status: dict[str, Any]
    try:
        from integration_health import check_all_integration_availability

        integrations_status = check_all_integration_availability()
    except Exception as exc:  # noqa: BLE001
        integrations_status = {"error": str(exc)}

    # Overall health summary so deploy-check.sh can grep one field
    fleet_node_count_raw = fleet_status.get("node_count", 0)
    fleet_node_count = fleet_node_count_raw if isinstance(fleet_node_count_raw, int) else 0
    healthy = (
        registry_status.get("loaded") is True
        and (fleet_node_count > 0 or MACHINE_ROLE != "hub")
        and not storage_handle_incident.get("detected", False)
    )

    return {
        "ok": bool(healthy),
        "hostname": HOSTNAME,
        "timestamp": datetime.now(UTC).isoformat(),
        "machine_registry": registry_status,
        "fleet_federation": fleet_status,
        "leader": leader_status,
        "deployment": deploy_info,
        "cache": cache_status,
        "wsl_vhdx_status": wsl_vhdx_status,
        "storage_handle_incident": storage_handle_incident,
        "integrations": integrations_status,
    }


@app.get("/api/diagnostics")
async def get_diagnostics(request: Request) -> dict:
    """Surface deployment + federation health for post-deploy validation.

    See _diagnostics_payload() for the schema contract. The endpoint is
    intentionally read-only and never raises — operators can curl this on a
    sick dashboard to see what's wrong.
    """
    _ = request  # FastAPI requires the parameter for middleware to attach
    return _diagnostics_payload()


# ─── Serve Frontend ──────────────────────────────────────────────────────────

FRONTEND_DIR = Path(__file__).parent.parent / "dist"

# Mount Vite build assets for fast serving (only if dist/assets exists)
_assets_dir = FRONTEND_DIR / "assets"
if _assets_dir.is_dir():
    app.mount("/assets", StaticFiles(directory=str(_assets_dir)), name="assets")

# Mount the PWA icon set for /icons/<name>.png. The dist build copies
# frontend/public/icons/ to dist/icons/ via vite build (the public/ dir
# semantics). Without this mount, /icons/icon-180.png requests fall through
# to the SPA catch-all and return index.html, which means Windows taskbar
# pinned shortcuts (and any browser that pre-fetches the apple-touch-icon)
# get HTML instead of a PNG and silently fall back to a generic icon.
_icons_dir = FRONTEND_DIR / "icons"
if _icons_dir.is_dir():
    app.mount("/icons", StaticFiles(directory=str(_icons_dir)), name="icons")


@app.get("/favicon.ico")
async def serve_favicon():
    """Serve /favicon.ico for browsers and taskbar shortcuts.

    Windows browsers always probe this URL when creating a pinned site
    shortcut. With no real ICO in the bundle, fall back to the SVG icon
    served with image/x-icon content type (the SVG renders fine in modern
    browsers; only legacy IE would have a problem).
    """
    favicon = FRONTEND_DIR / "favicon.ico"
    if favicon.exists():
        return FileResponse(favicon, media_type="image/x-icon")
    svg = FRONTEND_DIR / "icon.svg"
    if svg.exists():
        return FileResponse(svg, media_type="image/svg+xml")
    raise HTTPException(status_code=404, detail="favicon not found")


@app.get("/sw.js")
async def serve_service_worker():
    """Serve the PWA service worker. Must be at the origin root or PWA
    install fails."""
    sw = FRONTEND_DIR / "sw.js"
    if not sw.exists():
        raise HTTPException(status_code=404, detail="service worker not found")
    return FileResponse(
        sw,
        media_type="application/javascript",
        headers={"Cache-Control": "no-cache"},
    )


@app.get("/offline.html")
async def serve_offline():
    """Serve the PWA offline fallback page."""
    offline = FRONTEND_DIR / "offline.html"
    if not offline.exists():
        raise HTTPException(status_code=404, detail="offline page not found")
    return FileResponse(offline, media_type="text/html")


@app.get("/robots.txt")
async def serve_robots():
    """Serve robots.txt (currently disallows everything; this dashboard is
    a private operator console)."""
    robots = FRONTEND_DIR / "robots.txt"
    if not robots.exists():
        raise HTTPException(status_code=404, detail="robots.txt not found")
    return FileResponse(robots, media_type="text/plain")


@app.get("/")
async def serve_index():
    """Serve the dashboard HTML page."""
    index_path = FRONTEND_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path, headers={"Cache-Control": "no-cache"})
    fallback = (
        "<html><body style='"
        "background:#0f1117;color:#e6edf3;"
        "font-family:sans-serif;display:flex;"
        "align-items:center;justify-content:center;"
        "min-height:100vh;'>"
        "<div style='text-align:center'>"
        "<h1>API is running</h1>"
        "<p>Frontend index.html not found</p>"
        "<p><a href='/api/health' "
        "style='color:#58a6ff'>Health Check</a>"
        " · <a href='/docs' "
        "style='color:#58a6ff'>API Docs</a></p>"
        "</div></body></html>"
    )
    return HTMLResponse(content=fallback)


@app.get("/manifest.webmanifest")
async def serve_manifest():
    """Serve the mobile web app manifest."""
    manifest_path = FRONTEND_DIR / "manifest.webmanifest"
    if not manifest_path.exists():
        raise HTTPException(status_code=404, detail="manifest not found")
    return FileResponse(manifest_path, media_type="application/manifest+json")


@app.get("/icon.svg")
async def serve_icon():
    """Serve the mobile dashboard icon."""
    icon_path = FRONTEND_DIR / "icon.svg"
    if not icon_path.exists():
        raise HTTPException(status_code=404, detail="icon not found")
    return FileResponse(icon_path, media_type="image/svg+xml")


# ─── Fleet Agent Dispatcher API — see backend/routers/dispatch.py ─────────────
# Endpoints extracted to routers/dispatch.py and registered via app.include_router.

# ─── Credentials Probe — see backend/routers/credentials.py ──────────────────
# Endpoint extracted to routers/credentials.py and registered via app.include_router.

# ─── Maxwell-Daemon endpoints ─────────────────────────────────────────────────

DASHBOARD_FAQ: dict[str, str] = {
    "fleet": "The Fleet tab shows all runners in your fleet. Use it to start/stop runners and see hardware metrics.",
    "remediation": (
        "The Remediation tab lets you dispatch AI agents (Jules, Codex, Claude) to fix failing CI."
        " Move to top: Manual Dispatch is the primary control."
    ),
    "workflows": (
        "The Workflows tab lists all GitHub Actions workflows across repos."
        " Click a workflow to see run history and dispatch it manually."
    ),
    "credentials": (
        "The Credentials tab shows provider connection state."
        " No secrets are shown - only whether tools are installed and authenticated."
    ),
    "assessments": (
        "The Assessments tab lets you trigger code quality assessments for any repo and view score history."
    ),
    "code-requests": (
        "The Code Requests tab dispatches AI agents to plan and execute code requests"
        " with standards injection (TDD, DbC, DRY, LoD)."
    ),
    "feature-requests": (
        "The Feature Requests tab (now Code Requests) dispatches AI agents to plan and execute code requests"
        " with standards injection (TDD, DbC, DRY, LoD)."
    ),
    "queue": "The Queue tab shows live queued and in-progress workflows with auto-refresh every 15 seconds.",
    "history": "The History tab shows recent workflow runs across all repos, filterable by status.",
    "machines": "The Machines tab shows hardware telemetry for each fleet node.",
    "stats": "The Stats tab shows P50/P95 duration analytics and success rates across workflows.",
    "runner-plan": "The Runner Plan tab manages day/night runner capacity scheduling.",
    "dispatch": (
        "To dispatch a remediation agent: go to Remediation tab, select a failed run,"
        " choose a provider, preview the plan, then dispatch."
    ),
    "provider": (
        "Providers are AI agents: Jules API (cloud, Google), Codex CLI (OpenAI),"
        " Claude Code CLI (Anthropic), Ollama (local)."
    ),
    "loop guard": (
        "Loop guard prevents infinite retry loops. When the same failure repeats more than"
        " max_same_failure_attempts times, dispatch is blocked."
    ),
}


@app.post("/api/help/chat")
async def help_chat(
    payload: HelpChatRequest,
    request: Request,
    *,
    principal: Principal = Depends(require_scope("operator")),  # noqa: B008
) -> dict:
    """Answer a dashboard help question. Uses local FAQ first, falls back to Claude API if available."""
    question = payload.question
    current_tab = payload.current_tab

    # Try local FAQ match first
    q_lower = question.lower()
    faq_match = None
    for key, answer in DASHBOARD_FAQ.items():
        if key in q_lower:
            faq_match = answer
            break

    if faq_match:
        return {"answer": faq_match, "source": "faq"}

    # Try Claude API if available
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if anthropic_key:
        try:
            import httpx

            # Static system prefix first; volatile current_tab rides last in
            # the user message so the cached prefix stays stable (#5097).
            from assistant_tools import build_help_chat_payload  # noqa: PLC0415

            payload_json = build_help_chat_payload(question=question, current_tab=current_tab, model=DEFAULT_LLM_MODEL)
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(
                    "https://api.anthropic.com/v1/messages",
                    headers={
                        "x-api-key": anthropic_key,
                        "anthropic-version": "2023-06-01",
                        "content-type": "application/json",
                    },
                    json=payload_json,
                )
                if resp.status_code == 200:
                    data = resp.json()
                    answer = data.get("content", [{}])[0].get("text", "")
                    if answer:
                        return {"answer": answer, "source": "claude"}
        except Exception as e:  # noqa: BLE001
            log.warning("help_chat claude fallback failed: %s", e)

    # Generic fallback
    tab_help = DASHBOARD_FAQ.get(current_tab, "")
    if tab_help:
        return {"answer": f"For the {current_tab} tab: {tab_help}", "source": "faq"}
    return {
        "answer": (
            "Try the Remediation tab to dispatch agents for failing CI,"
            " or the Workflows tab to manually trigger workflows."
        ),
        "source": "fallback",
    }


# Assessments routes extracted to routers/assessments.py and registered via app.include_router (issue #358).


# Fleet orchestration routes, audit functions, and lock moved to
# orchestration_audit.py and routers/orchestration.py (issue #359).


# ─── Diagnostics & Launchers ──────────────────────────────────────────────────


# GET /api/deployment/git-drift extracted to routers/deployment.py (issue #357).


# Diagnostics summary route extracted to routers/diagnostics.py (issue #360).

# Restart-service route extracted to routers/diagnostics.py (issue #360).


# POST /api/launchers/generate is registered by routers/diagnostics.py
# (issue #360). The previously-inline copy here was a body-identical dead twin —
# shadowed by the router include above and never reached at runtime — and was
# removed for issue #941 (server.py god-module duplicate sweep). The duplicate
# guard in tests/test_no_duplicate_top_level_functions.py keeps it from coming
# back.


# ─── Hosted-Runner Billing Audit ─────────────────────────────────────────────
# Routes and logic extracted to routers/runner_audit.py (issue #298 batch 3).
# The audit background loop is started in _startup() via
# _runner_audit_router.start_audit_loop() below.

HOSTED_RUNNER_PATTERNS = re.compile(
    r"^(ubuntu-|windows-|macos-|GitHub Actions \d|Hosted Agent)",
    re.IGNORECASE,
)
_runner_audit_cache: dict[str, Any] = {
    "violations": [],
    "last_checked": None,
    "error": None,
}
_runner_audit_lock = asyncio.Lock()


# Inject dependencies into system router
_system_router.set_boot_time(BOOT_TIME)

# Inject dependencies into orchestration router (issue #359)
_orchestration_router.set_dependencies(
    app=app,
    fleet_control_local=_fleet_control_local,
    remote_fleet_control=_remote_fleet_control,
    get_fleet_nodes_impl=_get_fleet_nodes_impl,
    get_runner_capacity_snapshot=get_runner_capacity_snapshot,
    validate_runner_schedule=_validate_runner_schedule,
    sanitize_runner_schedule=_sanitize_runner_schedule,
    write_runner_schedule_config=_write_runner_schedule_config,
    runner_scheduler_apply_command=_runner_scheduler_apply_command,
    run_cmd=run_cmd,
    get_system_metrics_snapshot=_system_router.local_system_metrics_snapshot,
    runner_scheduler_bin=RUNNER_SCHEDULER_BIN,
    runner_schedule_config=RUNNER_SCHEDULE_CONFIG,
    runner_scheduler_state=RUNNER_SCHEDULER_STATE,
    runner_base_dir=RUNNER_BASE_DIR,
)
_system_router.set_host_memory_gb(HOST_MEMORY_GB)
_system_router.set_runner_capacity_snapshot_func(get_runner_capacity_snapshot)


# Conductor admission gate (issue #1282): wire the orchestrator capacity
# provider to the SAME runner-counting logic as /api/runners/fleet/capacity
# (DRY via routers.runner_helpers.count_runner_capacity). Reads the runner
# inventory through the shared ``runners`` cache so each admission decision
# reuses one GitHub round-trip per CacheTtl.RUNNERS_S window instead of issuing
# an uncached call on every Conductor poll.
async def _orchestrator_capacity_provider() -> dict[str, int]:
    from gh_utils import get_cached_org_runners  # noqa: PLC0415
    from routers.runner_helpers import count_runner_capacity  # noqa: PLC0415

    try:
        data = await get_cached_org_runners(ORG)
        runners = (data or {}).get("runners", []) or []
        return count_runner_capacity(runners)
    except Exception as exc:  # noqa: BLE001 — fail safe: report zero capacity
        log.warning("orchestrator capacity provider failed, denying by default: %s", exc)
        return {
            "idle_runners": 0,
            "online_runners": 0,
            "busy_runners": 0,
            "total_runners": 0,
        }


_orchestrator_api.set_capacity_provider(_orchestrator_capacity_provider)

# Inject dependencies into deployment router
_deployment_router.set_dependencies(
    app=app,
    get_fleet_nodes_impl=_get_fleet_nodes_impl,
    deployment_info=_deployment_info,
    read_expected_dashboard_version=_read_expected_dashboard_version,
    build_deployment_state=_build_deployment_state,
)

# Give diagnostics its own access to deployment metadata (issue #1748) so it can
# fall back to the deployed commit when there is no `.git` checkout to inspect
# (artifact installs). Registered here, next to the deployment router wiring,
# rather than importing `server` from diagnostics.py (circular import).
_diagnostics_router.set_deployment_info_getter(_deployment_info)

# Inject dependencies into reports/heavy_tests/assessments routers
_reports_router.set_reports_dir(REPORTS_DIR)
_heavy_tests_router.set_dependencies(run_cmd=run_cmd, heavy_test_repos=HEAVY_TEST_REPOS)
_assessments_router.set_run_cmd(run_cmd)


_leader_lock_fd = None


def _leader_lock_candidate_paths() -> list[str]:
    """Ordered lock-file paths for single-leader election (#666, #3172).

    The per-user candidate is resolved lazily: ``os.getuid`` exists only on
    POSIX, and interpolating it eagerly raised ``AttributeError`` for every
    Windows caller of the startup hook before any filtering could apply (#4977).
    """
    getuid = getattr(os, "getuid", None)
    raw = [
        os.environ.get("DASHBOARD_LEADER_LOCK_PATH"),
        "/var/run/runner-dashboard-leader.lock",
        f"/run/user/{getuid()}/runner-dashboard-leader.lock" if getuid is not None else None,
        os.path.expanduser("~/.cache/runner-dashboard-leader.lock"),
        "/tmp/runner-dashboard-leader.lock",
    ]
    return [p for p in raw if p]


def _acquire_leader_lock() -> bool:
    """Try to acquire the dashboard leader file lock.

    Returns True when this process holds the lock (leader). False when another
    process holds a reachable lock path — do not try alternate paths (#3172).

    Raises ``ImportError`` on non-POSIX platforms, where ``flock`` does not
    exist; the startup hook turns that into "run as leader without a file
    lock". The guard is explicit so a stubbed ``fcntl`` module under test (the
    Windows conftest injects a MagicMock) cannot fake a lock acquisition (#4977).
    """
    if os.name != "posix":
        raise ImportError("flock-based leader lock requires a POSIX platform")
    import fcntl

    global _leader_lock_fd
    acquired = False
    last_err: OSError | None = None
    for candidate in _leader_lock_candidate_paths():
        try:
            os.makedirs(os.path.dirname(candidate), exist_ok=True)
            _leader_lock_fd = open(candidate, "w")
        except OSError as exc:
            last_err = exc
            log.info(
                "Leader lock path %s unusable (%s); trying next candidate",
                candidate,
                exc,
            )
            if _leader_lock_fd is not None:
                try:
                    _leader_lock_fd.close()
                except OSError:
                    pass
                _leader_lock_fd = None
            continue

        try:
            fcntl.flock(_leader_lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)  # type: ignore[attr-defined]
        except BlockingIOError:
            try:
                _leader_lock_fd.close()
            except OSError:
                pass
            _leader_lock_fd = None
            log.info(
                "Leader lock %s is held by another instance; running as follower (not trying alternate lock paths)",
                candidate,
            )
            return False
        except OSError as exc:
            last_err = exc
            log.info(
                "Leader lock path %s unusable during flock (%s); trying next candidate",
                candidate,
                exc,
            )
            try:
                _leader_lock_fd.close()
            except OSError:
                pass
            _leader_lock_fd = None
            continue

        log.info("Acquired leader lock at %s", candidate)
        acquired = True
        break

    if not acquired:
        log.info(
            "Could not acquire leader lock on any candidate path; running as follower: %s",
            last_err,
        )
    return acquired


# Runner routing audit refresh route extracted to routers/diagnostics.py (issue #360).

import graceful_shutdown  # noqa: E402


@app.on_event("startup")
async def _startup() -> None:
    """Capture every background task the startup path spawns (#4750).

    The capture window is what the lifespan-shutdown sweep later cancels, so no
    ``create_task`` call site — here or inside a ``start_*`` helper — can escape it.
    """
    from wsl_serve_bridge import start_bridge

    graceful_shutdown.begin_task_capture()
    try:
        await _startup_background()
        app.state.wsl_bridge = await start_bridge(app)
    finally:
        graceful_shutdown.end_task_capture()


async def _startup_background() -> None:
    """Initialize HTTP clients and notify systemd on startup (issue #364)."""
    if os.environ.get("RUNNER_DASHBOARD_DEMO") == "1":
        log.info("Demo mode enabled; skipping external clients and background workers")
        return
    from oauth_config import OAuthConfig, validate_oauth_startup

    validate_oauth_startup(OAuthConfig.from_env())
    from dashboard_config import validate_loopback_auth_bind

    validate_loopback_auth_bind()

    from fleet_autoconfig import assert_valid_active_registry
    from overlay_contract import assert_overlay_ready

    # Issue #3079: refuse to start when a configured private overlay is
    # missing or invalid. No overlay configured -> no-op (unchanged behaviour).
    assert_overlay_ready()

    _startup_reg = load_machine_registry()
    # Issue #1169: Fail fast if an active machine or pool has invalid configuration
    assert_valid_active_registry(_startup_reg)

    from host_metrics_cache import warn_host_metrics_cache_at_startup

    warn_host_metrics_cache_at_startup()

    # Wire injected dependencies for extracted routers (issue #360)
    _repos_router.set_dependencies(
        cache_get=_cache_get,
        cache_set=_cache_set,
        cache_delete=_cache_delete,
        run_cmd=run_cmd,
        gh_api_admin=gh_api_admin,
        get_recent_org_repos=_get_recent_org_repos,
        get_fleet_nodes_impl=_get_fleet_nodes_impl,
        queue_impl=_queue_impl,
        pr_inventory=pr_inventory,
        issue_inventory=issue_inventory,
        linear_router=_linear_router,
        linear_inventory=linear_inventory,
        unified_issue_inventory=unified_issue_inventory,
        lease_synchronizer=lease_synchronizer,
        usage_monitoring=usage_monitoring,
        org=ORG,
        repos_ttl=float(CacheTtl.REPOS_S),
        ci_test_results_ttl=float(CacheTtl.CI_TEST_RESULTS_S),
        stats_ttl=float(CacheTtl.STATS_S),
        usage_monitoring_ttl=float(CacheTtl.USAGE_MONITORING_S),
    )
    _diagnostics_router.set_dependencies(
        get_git_drift=_deployment_router.get_git_drift,
        port=PORT,
        systemctl_bin=SYSTEMCTL_BIN,
        run_runner_audit_fn=_runner_audit_router._run_runner_audit,
    )
    # Initialize pooled HTTP clients
    initialize_http_clients()
    log.info("Initialized pooled HTTP clients with connection reuse")

    # Initialize Web Push transport (issue #1724)
    _push_router.init_push_transport()

    # Notify systemd that we are ready (issue #391 AC-3)
    if _sd_notify is not None:
        _sd_notify("READY=1\nWATCHDOG_USEC=120000000")  # 120s in microseconds
        log.info("Sent systemd READY=1 notification")
    else:
        log.debug("systemd.daemon not available; omitting sd_notify")

    # Start background lease reaper task (issue #708)
    asyncio.create_task(_lease_reaper_loop())

    from agent_bus.reaper import reaper_loop as _agent_bus_reaper_loop  # noqa: PLC0415

    asyncio.create_task(_agent_bus_reaper_loop())

    # Weekly agent usage report (#1865); no-op unless USAGE_REPORT_WEEKLY_ENABLED.
    from session_telemetry import get_session_telemetry_store  # noqa: PLC0415
    from usage_report import start_weekly_usage_report_loop  # noqa: PLC0415

    start_weekly_usage_report_loop(get_session_telemetry_store())

    if MACHINE_ROLE == "hub":  # one fleet-wide collector; every node syncing would multiply GitHub calls (#5218)
        from delivery_metrics.adapters.github import GhClientDeliveryCollector  # noqa: PLC0415
        from delivery_metrics.config import delivery_metrics_repos  # noqa: PLC0415
        from delivery_metrics.sync import start_delivery_metrics_sync_loop  # noqa: PLC0415

        start_delivery_metrics_sync_loop(GhClientDeliveryCollector, delivery_metrics_repos)

    from library.ingest import start_library_ingest_loop  # noqa: PLC0415

    start_library_ingest_loop()

    from activity_session_tailer_runtime import start_session_tailer_loop  # noqa: PLC0415

    start_session_tailer_loop(node=HOSTNAME)

    # Replay-store purge runs on every node regardless of leader status.
    asyncio.create_task(_periodic_replay_purge())

    # Claims mirror reconcile; no-op unless CLAIMS_MIRROR_RECONCILE_ENABLED (#4596).
    _claims_mirror_router.start_claims_mirror_loop()

    # A1: periodic systemd watchdog heartbeat. No-op outside systemd
    # (when _sd_notify is None or WATCHDOG_USEC is unset).
    asyncio.create_task(_systemd_watchdog_loop())

    # Barb replica outbox delivery loop; no-op unless BARB_AUTHORITY_* names another node (#1800)
    from staff.barb_runtime import drain_loop as _barb_drain_loop  # noqa: PLC0415

    asyncio.create_task(_barb_drain_loop())

    # Pre-warm fleet context snapshots off-loop on startup (#1768)
    from staff.chat_fleet_context import warm_fleet_context_snapshots

    asyncio.create_task(warm_fleet_context_snapshots())

    from email_intake.poller import email_intake_poll_loop  # noqa: PLC0415

    asyncio.create_task(email_intake_poll_loop())

    from github_app_auth import github_app_auth_configured  # noqa: PLC0415
    from staff.github_app_preflight import periodic_github_app_preflight_loop  # noqa: PLC0415
    from staff.runner import get_runner  # noqa: PLC0415

    if github_app_auth_configured():
        asyncio.create_task(periodic_github_app_preflight_loop(lambda: get_runner().roles()))

    from staff.provider_auth_preflight import periodic_provider_auth_evening_loop  # noqa: PLC0415

    asyncio.create_task(periodic_provider_auth_evening_loop(lambda: get_runner().machine))

    if MACHINE_ROLE == "hub":  # agent token files live on the hub; nodes would duplicate warnings (#3895)
        from agent_token_liveness import periodic_agent_token_loop  # noqa: PLC0415

        asyncio.create_task(periodic_agent_token_loop())

        from coordination.provider_marker_restore import (  # noqa: PLC0415
            periodic_provider_marker_restore_loop,
        )

        asyncio.create_task(periodic_provider_marker_restore_loop(node=HOSTNAME))
        asyncio.create_task(_fleet_router.host_history_loop())

        from coordination.overload import merge_queue_depth_loop  # noqa: PLC0415
        from staff.review_arm.policy import DEFAULT_REPOS  # noqa: PLC0415

        asyncio.create_task(merge_queue_depth_loop([f"{ORG}/{name}" for name in DEFAULT_REPOS]))  # #5219

    # Inject org into the audit router so it can query GitHub (issue #298)
    _runner_audit_router.set_org(ORG)

    # Security-scan scheduler (#2574). Every tick checks MACHINE_ROLE == "hub" and
    # schedule.enabled in config/security_scan.json, so nodes and a disabled
    # schedule never start a scan.
    from vuln_scan.scan_service import start_schedule_loop  # noqa: PLC0415

    start_schedule_loop()

    if dashboard_config.LIGHTWEIGHT_STARTUP:
        log.info(
            "DASHBOARD_LIGHTWEIGHT_STARTUP=1: skipping leader election and background hub tasks",
        )
        _runner_audit_router.set_org(ORG)
        return

    _start_leader_tasks_if_elected()


_LEADER_ROLE = "hub"


def _start_leader_background_tasks() -> None:
    """Start the hub-only loops; callers must already hold leadership."""
    _runner_audit_router.start_audit_loop()
    _linear_sync_router.start_sync_loop()  # issue #236
    _staff_schedule_router.start_scheduler()  # issue #1196, #1293


def _start_leader_tasks_if_elected() -> None:
    """Run leader election and start the leader loops only on the hub (#5138).

    ``DASHBOARD_LEADER=1`` is an explicit operator opt-in on any role. Without
    it, a non-hub role returns before touching the leader lock: those loops
    shell out to ``check_agent_claim`` and the ``gh`` wrapper (``pwsh
    mint-gh-token.ps1``), which wedged small nodes so ``/api/health`` timed out.
    Postcondition for a non-hub role without the opt-in: no lock is acquired
    and no leader task is scheduled.
    """
    if os.environ.get("DASHBOARD_LEADER") == "1":
        _start_leader_background_tasks()
        return
    if MACHINE_ROLE != _LEADER_ROLE:
        log.info(
            "MACHINE_ROLE=%s: skipping leader election and leader-only background tasks "
            "(set DASHBOARD_LEADER=1 to opt in)",
            MACHINE_ROLE,
        )
        return
    try:
        elected = _acquire_leader_lock()
    except ImportError:
        log.warning("fcntl not available on this platform, running without file lock")
        elected = True
    if elected:
        log.info("Starting leader background tasks")
        _start_leader_background_tasks()


@app.on_event("shutdown")
async def _shutdown() -> None:
    """Cancel background work within the grace budget, then close clients (issue #364, #4750).

    Pre-fix this only closed the pooled HTTP clients: the startup loops, staff
    scheduler, review-arm and live ``agent_communicate`` children outlived
    SIGTERM until systemd's TimeoutStopSec killed the unit mid-GitHub-write.
    """
    if bridge := getattr(app.state, "wsl_bridge", None):
        await bridge.shutdown()
        app.state.wsl_bridge = None
    report = await graceful_shutdown.shutdown_all()
    _usage_metrics_router.get_usage_tracker().flush()
    await shutdown_http_clients()
    _BROWSER_ACCESS_VALIDATOR.close()
    log.info("Closed pooled HTTP clients after background sweep %s", report)


# ─── Drain mode (issue #711) ──────────────────────────────────────────────────

_drain_mode: bool = False


@app.post("/_drain")
async def drain_endpoint(
    request: Request,
    caller: Principal = Depends(require_scope("admin")),  # noqa: B008
) -> dict:
    """Activate process-local draining and reject new mutations with HTTP 503.

    ``/readyz`` reports unready while draining. Requests already admitted are
    allowed to finish; this flag does not cancel or wait for in-flight work.

    Requires the ``admin`` scope and the CSRF ``X-Requested-With`` sentinel (#4274 F-04).
    Post-condition: _drain_mode is True after successful call.
    """
    global _drain_mode
    client_host = request.client.host if request.client else "unknown"
    _drain_mode = True
    log.info("/_drain activated by %s principal=%s", client_host, caller.id)
    return {"status": "draining"}


@app.post("/_undrain")
async def undrain_endpoint(
    request: Request,
    caller: Principal = Depends(require_scope("admin")),  # noqa: B008
) -> dict:
    """Clear process-local draining and resume normal mutation admission (#4274 F-04)."""
    global _drain_mode
    client_host = request.client.host if request.client else "unknown"
    _drain_mode = False
    log.info("/_undrain activated by %s principal=%s", client_host, caller.id)
    return {"status": "admitting"}


# ─── Main ─────────────────────────────────────────────────────────────────────


def _read_uvicorn_env_config() -> dict[str, int]:
    """Read uvicorn tuning knobs from environment variables (#393).

    Returns a dict with ``workers``, ``limit_concurrency``,
    ``timeout_keep_alive`` and ``timeout_graceful_shutdown`` (#4750).
    """

    def _int_env(name: str, default: int) -> int:
        raw = os.environ.get(name, "").strip()
        if not raw:
            return default
        try:
            return int(raw)
        except ValueError:
            log.warning("Invalid %s=%r, falling back to %d", name, raw, default)
            return default

    return {
        "workers": _int_env("WORKERS", 1),
        "limit_concurrency": _int_env("LIMIT_CONCURRENCY", 200),
        "timeout_keep_alive": _int_env("TIMEOUT_KEEP_ALIVE", 5),
        # #4750: without this uvicorn waits *forever* for open SSE/WS peers on
        # SIGTERM, which is how auto-deploy reached systemd's 90s TimeoutStopSec.
        "timeout_graceful_shutdown": _int_env("TIMEOUT_GRACEFUL_SHUTDOWN", 2),
    }


# ─── SPA deep-link fallback ───────────────────────────────────────────────────
# React Router (frontend/src/main.tsx) serves bookmarkable client-side routes —
# "/" (Fleet), "/t/:tabId" for every nav tab, and "/settings/push". A cold HTTP
# GET to one of those paths (a shared link or a bookmark opened fresh) has no
# matching backend route and would otherwise fall through to FastAPI's default
# 404, breaking the deep link on first load. The service worker doesn't paper
# over it either: frontend/public/sw.js answers navigations network-first and
# falls back to OFFLINE_URL, not index.html.
#
# This catch-all is registered LAST, so every explicit route and StaticFiles
# mount above (including the /assets and /icons mounts and the single-file
# routes for favicon/sw.js/manifest/etc.) takes precedence; only genuinely
# unmatched GETs reach here. We still 404 /api/* and known static prefixes so a
# typo'd endpoint or missing asset returns a real 404 instead of the SPA shell.
_SPA_FALLBACK_EXCLUDED_PREFIXES = ("api/", "assets/", "icons/", "docs", "openapi.json")


@app.get("/{full_path:path}")
async def serve_spa_fallback(full_path: str):
    """Serve the SPA shell (dist/index.html) for client-side routes so deep
    links like /t/queue and /settings/push load on a cold request.

    Excludes /api/* and known static prefixes, which must surface their own
    404 rather than be masked by the HTML shell.
    """
    if full_path.startswith(_SPA_FALLBACK_EXCLUDED_PREFIXES):
        raise HTTPException(status_code=404, detail="Not Found")
    index_path = FRONTEND_DIR / "index.html"
    if not index_path.exists():
        raise HTTPException(status_code=404, detail="Frontend index.html not found")
    return FileResponse(
        index_path,
        media_type="text/html",
        headers={"Cache-Control": "no-cache"},
    )


# ASGI entrypoint used for the "server:asgi_app" import string below (issue
# #1755): records the raw transport peer before uvicorn's proxy-header
# middleware rewrites scope["client"], so tailnet phone sign-in can tell a
# request relayed by the local tailscaled from a direct tailnet caller.
asgi_app = build_asgi_app(app)

if __name__ == "__main__":
    import uvicorn

    log.info("=" * 60)
    log.info("  D-sorganization Runner Dashboard v%s", dashboard_config.VERSION)
    log.info("  Local:   http://localhost:%s", PORT)
    log.info("  Network: http://0.0.0.0:%s", PORT)
    log.info("  API docs: http://localhost:%s/docs", PORT)
    log.info("  Health:   http://localhost:%s/api/health", PORT)
    log.info("  Org: %s | Host: %s", ORG, HOSTNAME)
    log.info("  Runners: %s @ %s", NUM_RUNNERS, RUNNER_BASE_DIR)
    log.info("=" * 60)

    _uvicorn_cfg = _read_uvicorn_env_config()

    # Issue #367 / #3029: only one worker can own process-local state.
    # Issue #1755: run the app wrapped in TransportPeerMiddleware +
    # ProxyHeadersMiddleware ourselves (via asgi_app / "server:asgi_app") and
    # tell uvicorn not to install its own proxy-header handling
    # (proxy_headers=False), so the resolved client address is computed
    # exactly once, by our wrapper, with the raw transport peer recorded
    # first. This keeps loopback-stays-loopback and XFF-from-127.0.0.1
    # behavior identical to before.
    uvicorn.run(
        asgi_app,
        # Issue #921: honor the operator-resolved bind host (DASHBOARD_HOST) instead
        # of a hardcoded 0.0.0.0. Defaults via dashboard_config.HOST (loopback when
        # DASHBOARD_LOOPBACK_AUTH=1, else 0.0.0.0 when DASHBOARD_HOST is unset),
        # preserving historical behavior while letting operators bind loopback-only.
        host=dashboard_config.HOST,  # noqa: S104 — default resolves to 0.0.0.0; see dashboard_config._resolve_bind_host
        port=PORT,
        log_level="warning",  # FastAPI handles its own logging
        workers=_uvicorn_cfg["workers"],
        limit_concurrency=_uvicorn_cfg["limit_concurrency"],
        timeout_keep_alive=_uvicorn_cfg["timeout_keep_alive"],
        timeout_graceful_shutdown=_uvicorn_cfg["timeout_graceful_shutdown"],
        proxy_headers=False,
    )
# ci-trigger
