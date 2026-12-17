"""Static regression checks for deploy hardening.

Includes regression tests for the directives added in issue #391:
MemoryMax, CPUQuota, TasksMax, RestrictNamespaces,
CapabilityBoundingSet, SystemCallFilter, LockPersonality,
MemoryDenyWriteExecute, ProtectHostname, ProtectClock, ProtectProc,
WatchdogSec, and the tightly-scoped sudoers drop-in.
"""

from __future__ import annotations  # noqa: E402

import re  # noqa: E402
import tomllib  # noqa: E402
from pathlib import Path  # noqa: E402

_ROOT = Path(__file__).parent.parent
_DEPLOY = _ROOT / "deploy"
_DOCKERFILE = _ROOT / "Dockerfile"
_LOCK = _ROOT / "requirements.lock.txt"
_UV_LOCK = _ROOT / "uv.lock"
_PYPROJECT = _ROOT / "pyproject.toml"

_PYTHON_313_SLIM_DIGEST = "09a17cad02668ae61ece136b4fd36ac3849e14f670ebedb637ea3e15580525bc"  # pragma: allowlist secret
_OPENSSL_DEBIAN_SECURITY_VERSION = "3.5.10-1~deb13u1"
_PCRE2_DEBIAN_SECURITY_VERSION = "10.46-1~deb13u3"
_CURL_DEBIAN_SECURITY_VERSION = "8.14.1-2+deb13u7"
_EXPAT_DEBIAN_SECURITY_VERSION = "2.9.0-1~deb13u1"
_ZLIB_DEBIAN_SECURITY_VERSION = "1:1.3.dfsg+really1.3.1-1+deb13u1"
_ZSTD_DEBIAN_SECURITY_VERSION = "1.5.7+dfsg-1+deb13u1"
_LIBC_DEBIAN_SECURITY_VERSION = "2.41-12+deb13u6"
_SHADOW_DEBIAN_SECURITY_VERSION = "1:4.17.5-0+deb13u1"

# ── Issue #391: new hardening directives ─────────────────────────────────────
# These must appear in both the .service template files AND in the setup.sh
# heredoc so that installed units stay in sync.
_NEW_HARDENING_DIRECTIVES_391 = (
    "RestrictNamespaces=user mnt net ipc uts pid",
    "CapabilityBoundingSet=",
    "SystemCallFilter=@system-service",
    "LockPersonality=true",
    "MemoryDenyWriteExecute=true",
    "ProtectHostname=true",
    "ProtectClock=true",
    "ProtectProc=invisible",
    "MemoryMax=2G",
    "CPUQuota=200%",
    "TasksMax=512",
    "WatchdogSec=0",
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_shared_deploy_lib_enables_strict_mode() -> None:
    content = _read(_DEPLOY / "lib.sh")
    assert "set -euo pipefail" in content


def test_update_deployed_requires_successful_backup() -> None:
    content = _read(_DEPLOY / "update-deployed.sh")
    assert 'backup_dir "$DEPLOY_DIR") || fail "Backup failed; aborting update"' in content
    assert 'fail "Backup returned empty path; aborting update"' in content


def test_update_deployed_builds_and_syncs_frontend_dist() -> None:
    content = _read(_DEPLOY / "update-deployed.sh")
    assert "npm ci" in content
    assert "npm run build" in content
    assert 'sync_dir "$REPO/dist" "$DEPLOY_DIR/dist"' in content


def test_refresh_token_requires_more_than_prefix() -> None:
    content = _read(_DEPLOY / "refresh-token.sh")
    assert "[A-Za-z0-9_]{30,}" in content


def test_node_self_heal_probes_unauthenticated_health_endpoint() -> None:
    content = _read(_DEPLOY / "node-self-heal.sh")
    assert "/health" in content
    assert "/api/version" not in content


def test_node_self_heal_checks_env_file_before_restart() -> None:
    content = _read(_DEPLOY / "node-self-heal.sh")
    assert "runner_dashboard_env_check.py" in content
    assert "alert:env_file_corrupt" in content
    assert 'env_file_ok}" -eq 1' in content


def test_setup_prefers_python_311_for_runtime_service() -> None:
    content = _read(_DEPLOY / "setup.sh")
    assert "command -v python3.11 || command -v python3" in content
    assert 'uv venv --python "${PYTHON_BIN}" "${DEPLOY_DIR}/.venv"' in content
    assert 'uv pip install --python "${DEPLOY_DIR}/.venv/bin/python"' in content


# ---------------------------------------------------------------------------
# Dockerfile hardening checks (issue #415)
# ---------------------------------------------------------------------------


def test_dockerfile_pins_base_image_to_digest() -> None:
    """FROM must reference a python:3.x-slim base pinned to a sha256 digest.

    Version-agnostic: tracks whatever python:3.<minor>-slim the Dockerfile
    pins rather than hardcoding a single minor version, so
    routine base-image bumps don't break this regression check.
    """
    content = _read(_DOCKERFILE)
    # Must include a sha256 digest pin on a python:3.x-slim base.
    digest_match = re.search(r"FROM python:(3\.\d+)-slim@sha256:[0-9a-f]{64}", content)
    assert digest_match, (
        "Dockerfile base image must be pinned to a specific sha256 digest, e.g. python:3.<minor>-slim@sha256:<hash>"
    )
    # Must NOT use a floating tag (same major.minor) without a digest.
    floating_tag = f"FROM python:{digest_match.group(1)}-slim\n"
    assert floating_tag not in content, (
        f"Dockerfile must not use the floating tag {floating_tag.strip()!r} without a digest"
    )


def test_dockerfile_python_is_allowed_by_project_metadata() -> None:
    """The container runtime must stay below the project's Python upper bound."""
    dockerfile = _read(_DOCKERFILE)
    base_match = re.search(r"FROM python:(\d+)\.(\d+)-slim@sha256:", dockerfile)
    assert base_match
    base_version = tuple(int(part) for part in base_match.groups())

    metadata = tomllib.loads(_read(_PYPROJECT))
    requires_python = metadata["project"]["requires-python"]
    upper_match = re.search(r"<(\d+)\.(\d+)", requires_python)
    assert upper_match, "requires-python must declare an exclusive upper minor bound"
    upper_bound = tuple(int(part) for part in upper_match.groups())

    assert base_version < upper_bound, (
        f"Dockerfile Python {base_version} violates requires-python {requires_python!r}; "
        "update project metadata and locked wheels before advancing the container runtime"
    )


def test_dockerfile_refreshes_cve_2026_14456_affected_packages() -> None:
    """The image must install Debian's fixed OpenSSL package set deterministically.

    Covers CVE-2026-107494 (QUIC frame queueing DoS) and CVE-2026-124709
    (QUIC stream memory-leak DoS), both fixed in 3.5.10-1~deb13u1.
    """
    content = _read(_DOCKERFILE)
    assert f"FROM python:3.13-slim@sha256:{_PYTHON_313_SLIM_DIGEST}" in content
    version_arg = "OPENSSL_DEBIAN_SECURITY_VERSION"
    assert f"ARG {version_arg}" not in content
    assert f"RUN {version_arg}='{_OPENSSL_DEBIAN_SECURITY_VERSION}'" in content
    for package in ("libssl3t64", "openssl", "openssl-provider-legacy"):
        assert f'{package}="${{{version_arg}}}"' in content
    assert "3.5.7-1~deb13u3" not in content
    assert "3.5.7-1~deb13u2" not in content
    assert "3.5.6-1~deb13u2" not in content
    assert "apt-get upgrade" not in content


def test_dockerfile_pins_pcre2_security_version() -> None:
    """The image must pin Debian's patched PCRE2 library version."""
    content = _read(_DOCKERFILE)
    assert f"libpcre2-8-0='{_PCRE2_DEBIAN_SECURITY_VERSION}'" in content, (
        f"Dockerfile must pin libpcre2-8-0 to patched version {_PCRE2_DEBIAN_SECURITY_VERSION}"
    )
    assert "libpcre2-8-0='10.46-1~deb13u2'" not in content, (
        "Dockerfile contains vulnerable PCRE2 package version 10.46-1~deb13u2"
    )


def test_dockerfile_pins_curl_security_package_family() -> None:
    """Curl and its installed library variants must share Debian's fixed version."""
    content = _read(_DOCKERFILE)
    version_arg = "CURL_DEBIAN_SECURITY_VERSION"
    assert f"ARG {version_arg}" not in content
    assert f"&& {version_arg}='{_CURL_DEBIAN_SECURITY_VERSION}'" in content
    for package in ("curl", "libcurl3t64-gnutls", "libcurl4t64"):
        assert f'{package}="${{{version_arg}}}"' in content
    assert "8.14.1-2+deb13u5" not in content


def test_dockerfile_pins_expat_security_version() -> None:
    """The image must install Debian's fixed expat runtime library."""
    content = _read(_DOCKERFILE)
    assert f"libexpat1='{_EXPAT_DEBIAN_SECURITY_VERSION}'" in content
    assert "libexpat1='2.8.3-1'" not in content


def test_dockerfile_pins_zlib_security_version() -> None:
    """Image must install Debian's fixed zlib1g (closes CVE-2026-76844, CVE-2026-85091)."""
    content = _read(_DOCKERFILE)
    assert f"zlib1g='{_ZLIB_DEBIAN_SECURITY_VERSION}'" in content
    assert "zlib1g='1:1.3.dfsg+really1.3.1-1+b1'" not in content


def test_dockerfile_pins_libzstd_security_version() -> None:
    """Image must install Debian's fixed libzstd1 (CVE-2026-124851)."""
    content = _read(_DOCKERFILE)
    assert f"libzstd1='{_ZSTD_DEBIAN_SECURITY_VERSION}'" in content


def test_dockerfile_pins_libc_security_version() -> None:
    """Image must install Debian's fixed glibc runtime and tools (CVE-2026-136270)."""
    content = _read(_DOCKERFILE)
    version_arg = "LIBC_DEBIAN_SECURITY_VERSION"
    assert f"ARG {version_arg}" not in content
    assert f"&& {version_arg}='{_LIBC_DEBIAN_SECURITY_VERSION}'" in content
    for package in ("libc-bin", "libc6"):
        assert f'{package}="${{{version_arg}}}"' in content, (
            f"Dockerfile must pin {package} to patched version {_LIBC_DEBIAN_SECURITY_VERSION}"
        )
    assert "2.41-12+deb13u4" not in content, "Dockerfile contains vulnerable glibc package version 2.41-12+deb13u4"


def test_dockerfile_pins_shadow_security_version() -> None:
    """Image must install Debian's fixed shadow-utils packages (CVE-2026-150246)."""
    content = _read(_DOCKERFILE)
    version_arg = "SHADOW_DEBIAN_SECURITY_VERSION"
    assert f"ARG {version_arg}" not in content
    assert f"&& {version_arg}='{_SHADOW_DEBIAN_SECURITY_VERSION}'" in content
    for package in ("login.defs", "passwd"):
        assert f'{package}="${{{version_arg}}}"' in content, (
            f"Dockerfile must pin {package} to patched version {_SHADOW_DEBIAN_SECURITY_VERSION}"
        )
    assert "1:4.17.4-2" not in content, "Dockerfile contains vulnerable shadow package version 1:4.17.4-2"


def test_uv_lock_urllib3_meets_security_baseline() -> None:
    """uv.lock must resolve urllib3 >= 2.8.0 to satisfy Trivy vulnerability gates."""
    assert _UV_LOCK.exists(), "uv.lock must exist"
    lock_data = tomllib.loads(_read(_UV_LOCK))
    packages = lock_data.get("package", [])
    urllib3_entries = [pkg for pkg in packages if pkg.get("name") == "urllib3"]
    assert urllib3_entries, "urllib3 must be present in uv.lock"
    for entry in urllib3_entries:
        version_str = str(entry.get("version", ""))
        parts = [int(part) for part in version_str.split(".")]
        version_tuple = tuple(parts)
        assert version_tuple >= (2, 8, 0), (
            f"urllib3 version {version_str!r} in uv.lock is below required security baseline 2.8.0"
        )


def test_uv_lock_msgpack_avoids_cve_2026_114613() -> None:
    """uv.lock must not pin msgpack 1.2.1 — pip-audit fails on ci-standard lint (#3115)."""
    assert _UV_LOCK.exists(), "uv.lock must exist"
    lock_data = tomllib.loads(_read(_UV_LOCK))
    packages = lock_data.get("package", [])
    msgpack_entries = [pkg for pkg in packages if pkg.get("name") == "msgpack"]
    assert msgpack_entries, "msgpack must be present in uv.lock (CacheControl transitive)"
    for entry in msgpack_entries:
        version_str = str(entry.get("version", ""))
        parts = [int(part) for part in version_str.split(".")]
        version_tuple = tuple(parts)
        assert version_tuple != (1, 2, 1), (
            f"msgpack {version_str!r} in uv.lock is vulnerable (CVE-2026-114613); use >= 1.2.2"
        )
        assert version_tuple >= (1, 2, 2), (
            f"msgpack version {version_str!r} in uv.lock is below required security baseline 1.2.2"
        )


def test_requirements_lock_urllib3_meets_security_baseline() -> None:
    """The container export must retain urllib3's patched security baseline."""
    content = _read(_LOCK)
    match = re.search(r"^urllib3==([0-9]+\.[0-9]+(?:\.[0-9]+)?)", content, re.MULTILINE)
    assert match, "requirements.lock.txt must contain an explicit urllib3 pin"
    version_str = match.group(1)
    parts = [int(part) for part in version_str.split(".")]
    version_tuple = tuple(parts)
    assert version_tuple >= (2, 8, 0), (
        f"urllib3 version {version_str!r} in requirements.lock.txt is below required security baseline 2.8.0"
    )


def test_dockerfile_installs_with_require_hashes() -> None:
    """pip install must use --require-hashes and reference the lock file."""
    content = _read(_DOCKERFILE)
    assert "--require-hashes" in content, "Dockerfile pip install must use --require-hashes for supply-chain security"
    assert "requirements.lock.txt" in content, (
        "Dockerfile must install from requirements.lock.txt (not plain requirements.txt)"
    )


def test_dockerfile_has_healthcheck() -> None:
    """HEALTHCHECK directive must be present and target /livez."""
    content = _read(_DOCKERFILE)
    assert "HEALTHCHECK" in content, "Dockerfile must include a HEALTHCHECK directive"
    assert "/livez" in content, "HEALTHCHECK must target the /livez endpoint"


def test_dockerfile_runs_as_non_root_user() -> None:
    """USER directive must be present and use a non-root UID (not root / 0)."""
    content = _read(_DOCKERFILE)
    assert re.search(r"^USER\s+(?!0\b|root\b)\S+", content, re.MULTILINE), (
        "Dockerfile must include a USER directive set to a non-root user"
    )


def test_dockerfile_appuser_has_writable_config_home() -> None:
    """appuser must own ~/.config/runner-dashboard so import-time secret persistence works."""
    content = _read(_DOCKERFILE)
    assert "--no-create-home" not in content, (
        "Dockerfile must not use --no-create-home; SESSION_SECRET persistence writes under ~/"
    )
    assert "/home/appuser/.config/runner-dashboard" in content, (
        "Dockerfile must pre-create appuser config dir for container smoke tests"
    )


def test_dockerfile_includes_built_frontend_dist() -> None:
    """Smoke test expects the SPA shell at /; the image must ship dist/index.html."""
    content = _read(_DOCKERFILE)
    assert "frontend-build" in content
    assert "COPY --from=frontend-build" in content
    assert "./dist/" in content


def test_requirements_lock_file_exists() -> None:
    """requirements.lock.txt must exist alongside requirements.txt."""
    assert _LOCK.exists(), (
        "requirements.lock.txt is missing; "
        "regenerate with: pip-compile --generate-hashes --output-file requirements.lock.txt requirements.txt"
    )


def test_requirements_lock_contains_hashes() -> None:
    """requirements.lock.txt must contain --hash= entries for supply-chain pinning."""
    content = _read(_LOCK)
    assert "--hash=sha256:" in content, "requirements.lock.txt must contain sha256 hashes for every package"


# ── Issue #391: runner-dashboard.service template ────────────────────────────


def test_dashboard_service_allows_wsl_interop_address_families() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "Environment=WSL_INTEROP=/run/WSL/1_interop" in content
    assert "RestrictAddressFamilies=" in content
    assert "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX" not in content


def test_dashboard_service_has_restrict_namespaces() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    # #1698: cursor-agent --sandbox enabled (#1586) runs commands in bubblewrap, which
    # needs these namespace types; Codex also unshares pid. cgroup stays forbidden.
    directive = next(line for line in content.splitlines() if line.startswith("RestrictNamespaces="))
    assert set(directive.split("=", 1)[1].split()) == {"user", "mnt", "net", "ipc", "uts", "pid"}
    assert "RestrictNamespaces=true" not in content


def test_dashboard_service_allows_cursor_sandbox_syscalls() -> None:
    """#1698: bubblewrap remounts / and pivots root (@mount), then applies Landlock and seccomp."""
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "SystemCallFilter=@mount landlock_create_ruleset landlock_add_rule landlock_restrict_self seccomp" in content


_CURSOR_SANDBOX_DROPIN = _DEPLOY / "systemd-dropins" / "40-cursor-sandbox.conf"


def test_cursor_sandbox_dropin_matches_unit_template() -> None:
    """#1698: existing nodes get the same allowances as a drop-in; it must not drift from the unit."""
    dropin = _read(_CURSOR_SANDBOX_DROPIN)
    unit = _read(_DEPLOY / "runner-dashboard.service")
    lines = [ln.strip() for ln in dropin.splitlines() if ln.strip() and not ln.startswith("#")]
    assert lines[0] == "[Service]"
    # The empty assignment resets the unit's value before the allow-list is applied.
    assert lines[1:3] == ["RestrictNamespaces=", "RestrictNamespaces=user mnt net ipc uts pid"]
    filters = [ln for ln in lines if ln.startswith("SystemCallFilter=")]
    assert len(filters) == 1
    assert "~" not in filters[0], "an additive allow-list must not become a deny-list"
    assert filters[0] in unit


def test_update_deployed_installs_cursor_sandbox_dropin_before_restart() -> None:
    content = _read(_DEPLOY / "update-deployed.sh")
    assert "systemd-dropins/40-cursor-sandbox.conf" in content
    install = content.index(
        "    install_cursor_sandbox_dropin\n", content.index('if [[ "$DEPLOY_SCOPE" == "system" ]]; then')
    )
    restart = content.index('deployment_service_command "$DEPLOY_SCOPE" manage restart "$SERVICE"')
    assert install < restart, "the drop-in must be in place before the service restarts"
    assert "daemon-reload" in content


def test_dashboard_service_has_capability_bounding_set() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "CapabilityBoundingSet=" in content


def test_dashboard_service_has_syscall_filter() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "SystemCallFilter=@system-service" in content


def test_dashboard_service_has_lock_personality() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "LockPersonality=true" in content


def test_dashboard_service_has_memory_deny_write_execute() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "MemoryDenyWriteExecute=true" in content


def test_dashboard_service_has_protect_hostname() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "ProtectHostname=true" in content


def test_dashboard_service_has_protect_clock() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "ProtectClock=true" in content


def test_dashboard_service_has_protect_proc() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "ProtectProc=invisible" in content


def test_dashboard_service_has_memory_max() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "MemoryMax=2G" in content


def test_dashboard_service_has_cpu_quota() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "CPUQuota=200%" in content


def test_dashboard_service_has_tasks_max() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "TasksMax=512" in content


def test_dashboard_service_has_watchdog_sec() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "WatchdogSec=0" in content


def test_dashboard_service_type_is_simple() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "Type=simple" in content
    assert "\nType=notify\n" not in content


def test_dashboard_service_ignores_tailscale_restore_failures() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "ExecStartPost=-/home/YOUR_USER/actions-runners/dashboard/wsl-mirrored-port-helper.sh restore" in content
    assert "hub_tailnet_serve.py ensure" in content


def test_dashboard_service_collects_crash_diagnostics() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "ExecStopPost=-/home/YOUR_USER/actions-runners/dashboard/collect-crash-diagnostics.sh" in content


def test_dashboard_service_exposes_runner_base_dir() -> None:
    content = _read(_DEPLOY / "runner-dashboard.service")
    assert "Environment=RUNNER_BASE_DIR=/home/YOUR_USER/actions-runners" in content  # pragma: allowlist secret


# ── Issue #391: runner-autoscaler.service template ───────────────────────────


def test_autoscaler_service_has_restrict_address_families() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX" in content


def test_autoscaler_service_has_restrict_namespaces() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "RestrictNamespaces=true" in content


def test_autoscaler_service_has_capability_bounding_set() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "CapabilityBoundingSet=" in content


def test_autoscaler_service_has_syscall_filter() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "SystemCallFilter=@system-service" in content


def test_autoscaler_service_has_lock_personality() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "LockPersonality=true" in content


def test_autoscaler_service_has_memory_deny_write_execute() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "MemoryDenyWriteExecute=true" in content


def test_autoscaler_service_has_protect_hostname() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "ProtectHostname=true" in content


def test_autoscaler_service_has_protect_clock() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "ProtectClock=true" in content


def test_autoscaler_service_has_protect_proc() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "ProtectProc=invisible" in content


def test_autoscaler_service_has_memory_max() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "MemoryMax=2G" in content


def test_autoscaler_service_has_cpu_quota() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "CPUQuota=200%" in content


def test_autoscaler_service_has_tasks_max() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "TasksMax=512" in content


def test_autoscaler_service_has_watchdog_sec() -> None:
    content = _read(_DEPLOY / "runner-autoscaler.service")
    assert "WatchdogSec=120" in content


# ── Issue #391: setup.sh heredoc parity ──────────────────────────────────────


def test_setup_sh_has_new_hardening_directives() -> None:
    """setup.sh must reference the service template that contains all #391 directives."""
    setup_content = _read(_DEPLOY / "setup.sh")
    # setup.sh copies from the template file rather than using a heredoc
    assert "runner-dashboard.service" in setup_content
    assert "sed" in setup_content
    # The template file itself contains all hardening directives
    template_content = _read(_DEPLOY / "runner-dashboard.service")
    missing = [d for d in _NEW_HARDENING_DIRECTIVES_391 if d not in template_content]
    assert not missing, f"runner-dashboard.service template missing hardening directives from issue #391: {missing}"


# ── Issue #391: sudoers drop-in ───────────────────────────────────────────────


def test_sudoers_dropin_exists() -> None:
    assert (_DEPLOY / "sudoers.d-runner-dashboard").exists(), (
        "deploy/sudoers.d-runner-dashboard must exist (issue #391 AC-6)"
    )


def test_sudoers_dropin_covers_required_unit_names() -> None:
    content = _read(_DEPLOY / "sudoers.d-runner-dashboard")
    assert "actions.runner." in content, "sudoers must cover actions.runner.* units"
    assert "maxwell-daemon.service" in content, "sudoers must cover maxwell-daemon.service"
    assert "runner-scheduler.service" in content, "sudoers must cover runner-scheduler.service"


def test_sudoers_dropin_restricts_to_safe_verbs() -> None:
    content = _read(_DEPLOY / "sudoers.d-runner-dashboard")
    # Must include the read-only and lifecycle verbs.
    assert "is-active" in content
    assert "start" in content
    assert "stop" in content
    assert "restart" in content
    # Must NOT grant broad sudo (e.g., ALL) beyond the Cmnd_Alias.
    lines = [ln.strip() for ln in content.splitlines() if not ln.strip().startswith("#")]
    nopasswd_lines = [ln for ln in lines if "NOPASSWD" in ln]
    for ln in nopasswd_lines:
        assert "ALL=(root) NOPASSWD: RUNNER_DASHBOARD_SYSTEMCTL" in ln or "YOUR_USER" in ln, (
            f"Unexpected broad grant in sudoers: {ln}"
        )


def test_setup_sh_installs_sudoers_dropin() -> None:
    content = _read(_DEPLOY / "setup.sh")
    assert "sudoers.d-runner-dashboard" in content, (
        "setup.sh must reference and install the sudoers drop-in (issue #391 AC-6)"
    )
    assert "/etc/sudoers.d/runner-dashboard" in content


# ── Issue #341: rollback.sh integrity and health probe ───────────────────────


def test_rollback_sh_exits_nonzero_on_integrity_failure() -> None:
    """rollback.sh must call fail() (which exits 1) when sha256sum check fails."""
    content = _read(_DEPLOY / "rollback.sh")
    assert "sha256sum -c" in content, "rollback.sh must verify backup integrity with sha256sum"
    assert 'fail "Backup integrity check FAILED' in content


def test_rollback_sh_has_health_probe_with_retry() -> None:
    """rollback.sh must curl /api/health and retry up to HEALTH_RETRIES times."""
    content = _read(_DEPLOY / "rollback.sh")
    assert "HEALTH_RETRIES" in content, "rollback.sh must define HEALTH_RETRIES"
    assert "/api/health" in content, "rollback.sh must probe /api/health after restart"
    assert "sleep" in content, "rollback.sh must sleep between health probe retries"
    assert 'fail "Health probe failed' in content, "rollback.sh must exit non-zero when health probe exhausts retries"


def test_rollback_sh_supports_db_migration_rollback() -> None:
    """rollback.sh must attempt alembic downgrade -1 when alembic is present."""
    content = _read(_DEPLOY / "rollback.sh")
    assert "alembic" in content, "rollback.sh must support DB migration rollback via alembic"
    assert "downgrade -1" in content


def test_rollback_sh_set_euo_pipefail() -> None:
    """rollback.sh must fail hard on any error."""
    content = _read(_DEPLOY / "rollback.sh")
    assert "set -euo pipefail" in content


def test_lib_sh_backup_dir_writes_manifest() -> None:
    """backup_dir() in lib.sh must write a SHA256 manifest alongside the backup."""
    content = _read(_DEPLOY / "lib.sh")
    assert "sha256sum" in content, "lib.sh backup_dir() must write a SHA256 manifest"
    assert "manifest" in content


def test_rollback_sh_list_shows_integrity_status() -> None:
    """rollback.sh --list must display integrity check status for each backup."""
    content = _read(_DEPLOY / "rollback.sh")
    assert "_integrity_status" in content
    assert "--list" in content


def test_autoscaler_unit_load_per_core_matches_code_default() -> None:
    """The systemd unit's baked-in AUTOSCALER_LOAD_PER_CORE must match the code default.

    Pin both values together so deploy templates cannot drift from the code
    policy used by the autoscaler.
    """
    unit = _read(_DEPLOY / "runner-autoscaler.service")
    match = re.search(r"^Environment=AUTOSCALER_LOAD_PER_CORE=([\d.]+)\s*$", unit, re.M)
    assert match is not None, "Environment=AUTOSCALER_LOAD_PER_CORE missing from unit file"
    unit_value = float(match.group(1))
    code = _read(_ROOT / "backend" / "autoscaler_config.py")
    code_match = re.search(r'AUTOSCALER_LOAD_PER_CORE",\s*([\d.]+)(?:,\s*minimum=[\d.]+)?\s*\)', code)
    assert code_match is not None, "code default for AUTOSCALER_LOAD_PER_CORE not found"
    assert float(code_match.group(1)) == unit_value, (
        "deploy/runner-autoscaler.service Environment= value must match the code default in "
        "backend/autoscaler_config.py"
    )


def test_autoscaler_unit_pins_recovery_floor_defaults() -> None:
    """Deploy template must keep a minimum pool online and restore after pressure."""
    unit = _read(_DEPLOY / "runner-autoscaler.service")
    assert "Environment=AUTOSCALER_MIN_ONLINE=2" in unit
    assert "Environment=AUTOSCALER_RECOVERY_MIN_ONLINE=4" in unit


def test_deploy_host_does_not_restart_runner_units_by_default() -> None:
    """Normal deployment must not stampede every runner after applying drop-ins."""
    script = _read(_DEPLOY / "deploy-host.sh")
    assert "RESTART_UNITS=0" in script
    assert "--restart-units" in script
    assert 'if [[ "$RESTART_UNITS" == "1"' in script
    assert "runner-autoscaler.service will restore capacity after pressure checks" in script
