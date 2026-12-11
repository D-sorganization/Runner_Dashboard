"""Tests for deploy/refresh-maintenance-assets.sh (#1927): hosts must not drift onto stale schedulers."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from bash_host import BASH, SKIP_REASON, as_bash_path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
SCRIPT = DEPLOY / "refresh-maintenance-assets.sh"

# Modules runner-scheduler imports from its own directory (#5117).
SCHEDULER_SIBLINGS = ("runner_target_contract.py", "runner_scheduler_host_pressure.py")

pytestmark = pytest.mark.skipif(BASH is None, reason=SKIP_REASON)


class _Prefix:
    """A throwaway install prefix standing in for /usr/local and /etc/systemd/system."""

    def __init__(self, root: Path) -> None:
        self.bin = root / "bin"
        self.sbin = root / "sbin"
        self.units = root / "units"
        self.share = root / "share"
        for d in (self.bin, self.sbin, self.units, self.share):
            d.mkdir()
        self.log = root / "systemctl.log"
        self.systemctl = root / "fake-systemctl"
        self.systemctl.write_text(f'#!/usr/bin/env bash\necho "$*" >> "{as_bash_path(self.log)}"\n', encoding="utf-8")
        self.systemctl.chmod(0o755)

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        assert BASH
        env_prefix = {
            "MAINT_BIN_DIR": as_bash_path(self.bin),
            "MAINT_SBIN_DIR": as_bash_path(self.sbin),
            "MAINT_UNIT_DIR": as_bash_path(self.units),
            "MAINT_SHARE_DIR": as_bash_path(self.share),
            "MAINT_SUDO": "",
            "MAINT_SYSTEMCTL": as_bash_path(self.systemctl),
        }
        exports = "; ".join(f"export {k}='{v}'" for k, v in env_prefix.items())
        cmd = f'{exports}; bash "{as_bash_path(SCRIPT)}" {" ".join(args)}'
        return subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, check=False, timeout=60)

    def systemctl_calls(self) -> list[str]:
        return self.log.read_text(encoding="utf-8").splitlines() if self.log.exists() else []


@pytest.fixture
def prefix(tmp_path: Path) -> _Prefix:
    return _Prefix(tmp_path)


def _provision(prefix: _Prefix, scheduler_text: str = "# stale scheduler\n") -> Path:
    """A host provisioned by install-runner-maintenance.sh with an old scheduler."""
    installed = prefix.bin / "runner-scheduler"
    installed.write_text(scheduler_text, encoding="utf-8", newline="")
    for name in SCHEDULER_SIBLINGS:
        (prefix.bin / name).write_bytes((DEPLOY / name).read_bytes())
    (prefix.units / "runner-scheduler.service").write_text(
        f"[Service]\nExecStart=/venv/bin/python {as_bash_path(installed)} --apply\n", encoding="utf-8"
    )
    return installed


def test_script_exists_with_lf_endings() -> None:
    assert SCRIPT.exists()
    assert b"\r" not in SCRIPT.read_bytes()


def test_stale_installed_scheduler_is_refreshed_from_repo(prefix: _Prefix) -> None:
    installed = _provision(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert installed.read_bytes() == (DEPLOY / "runner-scheduler.py").read_bytes()


def test_scheduler_sibling_modules_are_installed_and_resolve_standalone(prefix: _Prefix, tmp_path: Path) -> None:
    """An old host keeps only /usr/local/bin/runner-scheduler; it imports two siblings (#5128)."""
    _provision(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    for module in ("runner_target_contract.py", "runner_scheduler_host_pressure.py"):
        assert (prefix.bin / module).read_bytes() == (DEPLOY / module).read_bytes()
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    invocation = subprocess.run(
        [sys.executable, str(prefix.bin / "runner-scheduler"), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert invocation.returncode == 0, invocation.stderr


def test_current_scheduler_is_left_untouched(prefix: _Prefix) -> None:
    installed = _provision(prefix, (DEPLOY / "runner-scheduler.py").read_text(encoding="utf-8"))
    before = installed.stat().st_mtime_ns

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert installed.stat().st_mtime_ns == before


def test_qualified_release_host_is_skipped(prefix: _Prefix) -> None:
    """Qualified-release hosts run the scheduler from the release dir, not /usr/local/bin."""
    (prefix.units / "runner-scheduler.service").write_text(
        "[Service]\nExecStart=/opt/rel/4.10-abc/runtime/bin/python /opt/rel/4.10-abc/runner-scheduler.py --apply\n",
        encoding="utf-8",
    )

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert not (prefix.bin / "runner-scheduler").exists()


def test_unprovisioned_host_is_not_provisioned_by_update(prefix: _Prefix) -> None:
    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert not (prefix.bin / "runner-scheduler").exists()


def test_cache_trim_assets_refreshed_and_systemd_reloaded(prefix: _Prefix) -> None:
    _provision(prefix, (DEPLOY / "runner-scheduler.py").read_text(encoding="utf-8"))
    (prefix.sbin / "wsl-cache-trim").write_text("old\n", encoding="utf-8")
    (prefix.units / "wsl-cache-trim.timer").write_text("old\n", encoding="utf-8")
    (prefix.units / "wsl-cache-trim.service").write_text("old\n", encoding="utf-8")

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert (prefix.sbin / "wsl-cache-trim").read_bytes() == (DEPLOY / "wsl-cache-trim").read_bytes()
    assert (prefix.units / "wsl-cache-trim.timer").read_bytes() == (DEPLOY / "wsl-cache-trim.timer").read_bytes()
    assert "daemon-reload" in prefix.systemctl_calls()


def test_no_daemon_reload_when_units_unchanged(prefix: _Prefix) -> None:
    _provision(prefix, (DEPLOY / "runner-scheduler.py").read_text(encoding="utf-8"))

    prefix.run()

    assert prefix.systemctl_calls() == []


def test_check_mode_reports_drift_without_writing(prefix: _Prefix) -> None:
    installed = _provision(prefix)

    result = prefix.run("--check")

    assert result.returncode == 1
    assert "runner-scheduler" in result.stdout + result.stderr
    assert installed.read_text(encoding="utf-8") == "# stale scheduler\n"


def test_check_mode_passes_when_current_or_skipped(prefix: _Prefix) -> None:
    _provision(prefix, (DEPLOY / "runner-scheduler.py").read_text(encoding="utf-8"))
    assert prefix.run("--check").returncode == 0


def test_update_deployed_and_deploy_check_wire_the_refresh() -> None:
    update = (DEPLOY / "update-deployed.sh").read_text(encoding="utf-8")
    check = (DEPLOY / "deploy-check.sh").read_text(encoding="utf-8")
    assert "refresh-maintenance-assets.sh" in update
    assert "refresh-maintenance-assets.sh" in check and "--check" in check


# --- runner hooks (2026-10-17): the restore timer only restores MISSING hooks, so
# content drift must be fixed here, from the deployed repo copy. -------------------

HOOKS = ("job-started.sh", "job-completed.sh", "force-drain.sh")


def _install_hooks(prefix: _Prefix, text: str = "# stale 3,697-byte hook\n") -> Path:
    hook_dir = prefix.bin / "runner-hooks"
    hook_dir.mkdir()
    for hook in HOOKS:
        (hook_dir / hook).write_text(text, encoding="utf-8")
    return hook_dir


def test_stale_runner_hooks_are_refreshed_from_repo(prefix: _Prefix) -> None:
    hook_dir = _install_hooks(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    for hook in HOOKS:
        assert (hook_dir / hook).read_bytes() == (DEPLOY / "runner-hooks" / hook).read_bytes()


def test_missing_runner_hooks_are_not_provisioned(prefix: _Prefix) -> None:
    """An absent hook is runner-hooks-restore.sh's job; refresh only fixes drift."""
    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert not (prefix.bin / "runner-hooks").exists()


def test_check_mode_reports_runner_hook_drift_without_writing(prefix: _Prefix) -> None:
    hook_dir = _install_hooks(prefix)

    result = prefix.run("--check")

    assert result.returncode == 1
    assert "job-started.sh" in result.stdout
    assert (hook_dir / "job-started.sh").read_text(encoding="utf-8") == "# stale 3,697-byte hook\n"


def test_current_runner_hooks_pass_check(prefix: _Prefix) -> None:
    hook_dir = prefix.bin / "runner-hooks"
    hook_dir.mkdir()
    for hook in HOOKS:
        (hook_dir / hook).write_bytes((DEPLOY / "runner-hooks" / hook).read_bytes())

    assert prefix.run("--check").returncode == 0


# --- runner-hooks-restore itself (#1975) --------------------------------------
# hub-a 2026-10-17: refresh installed the #1971 hooks at 13:39Z and the
# installed pre-#1971 restore script ("differs from source -> reinstall")
# downgraded them from a stale /opt checkout at 13:43Z, on every 5-min tick.


def test_stale_installed_restore_script_is_refreshed(prefix: _Prefix) -> None:
    installed = prefix.bin / "runner-hooks-restore"
    installed.write_text("# pre-#1971 restore that rewrites hook content\n", encoding="utf-8")

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    assert installed.read_bytes() == (DEPLOY / "runner-hooks-restore.sh").read_bytes()


def test_check_mode_reports_restore_script_drift(prefix: _Prefix) -> None:
    installed = prefix.bin / "runner-hooks-restore"
    installed.write_text("# old\n", encoding="utf-8")

    result = prefix.run("--check")

    assert result.returncode == 1
    assert "runner-hooks-restore" in result.stdout
    assert installed.read_text(encoding="utf-8") == "# old\n"


def test_missing_restore_script_is_not_provisioned(prefix: _Prefix) -> None:
    assert prefix.run().returncode == 0
    assert not (prefix.bin / "runner-hooks-restore").exists()


# --- the restore timer's hook source (#1977) ------------------------------------
# HOOK_SRC_DIR was /opt/runner-dashboard/deploy/runner-hooks: a 2026-07-31 checkout
# on hub-a, absent on node-a and node-b (restore silently a no-op).
# Refresh now keeps a mirror of the repo hooks current and points the unit at it.

_HOOKS = ("job-started.sh", "job-completed.sh", "force-drain.sh")
_SOURCE_DROPIN = "runner-hooks-restore.service.d/20-hook-source.conf"


def _provision_restore(prefix: _Prefix) -> None:
    (prefix.bin / "runner-hooks-restore").write_bytes((DEPLOY / "runner-hooks-restore.sh").read_bytes())
    (prefix.units / "runner-hooks-restore.service").write_text(
        "[Service]\nEnvironment=HOOK_SRC_DIR=/opt/runner-dashboard/deploy/runner-hooks\n", encoding="utf-8"
    )


def test_hook_source_mirror_is_created_and_matches_repo(prefix: _Prefix) -> None:
    _provision_restore(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    for hook in _HOOKS:
        assert (prefix.share / "runner-hooks" / hook).read_bytes() == (DEPLOY / "runner-hooks" / hook).read_bytes()


def test_stale_hook_source_mirror_is_refreshed(prefix: _Prefix) -> None:
    _provision_restore(prefix)
    mirror = prefix.share / "runner-hooks"
    mirror.mkdir()
    (mirror / "job-started.sh").write_text("# 2026-07-31 job-started\n", encoding="utf-8")

    assert prefix.run().returncode == 0
    assert (mirror / "job-started.sh").read_bytes() == (DEPLOY / "runner-hooks" / "job-started.sh").read_bytes()


def test_restore_unit_is_pointed_at_the_mirror_with_one_daemon_reload(prefix: _Prefix) -> None:
    _provision_restore(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    dropin = (prefix.units / _SOURCE_DROPIN).read_text(encoding="utf-8")
    assert f"Environment=HOOK_SRC_DIR={as_bash_path(prefix.share / 'runner-hooks')}" in dropin
    assert prefix.systemctl_calls().count("daemon-reload") == 1

    prefix.log.unlink()
    assert prefix.run().returncode == 0
    assert prefix.systemctl_calls() == []


def test_host_without_restore_gets_no_mirror_or_dropin(prefix: _Prefix) -> None:
    assert prefix.run().returncode == 0
    assert not (prefix.share / "runner-hooks").exists()
    assert not (prefix.units / _SOURCE_DROPIN).exists()


def test_check_mode_reports_missing_mirror_and_dropin_without_writing(prefix: _Prefix) -> None:
    _provision_restore(prefix)

    result = prefix.run("--check")

    assert result.returncode == 1
    assert "runner-hooks" in result.stdout and "20-hook-source.conf" in result.stdout
    assert not (prefix.share / "runner-hooks").exists()
    assert not (prefix.units / _SOURCE_DROPIN).exists()
    assert prefix.systemctl_calls() == []


def test_installer_points_restore_at_the_mirror() -> None:
    src = (DEPLOY / "install-runner-maintenance.sh").read_text(encoding="utf-8")
    assert "/opt/runner-dashboard" not in src
    assert "/usr/local/share/runner-hooks" in src


# --- scheduler sibling modules (#5117) ----------------------------------------
# runner-scheduler imports runner_target_contract and
# runner_scheduler_host_pressure from its own directory. Refreshing only the
# scheduler left the unit dying on ModuleNotFoundError.


def _stale_scheduler_siblings(prefix: _Prefix) -> None:
    for name in SCHEDULER_SIBLINGS:
        (prefix.bin / name).write_text(f"# stale {name}\n", encoding="utf-8")


def test_stale_scheduler_siblings_are_refreshed(prefix: _Prefix) -> None:
    _provision(prefix)
    _stale_scheduler_siblings(prefix)

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    for name in SCHEDULER_SIBLINGS:
        assert (prefix.bin / name).read_bytes() == (DEPLOY / name).read_bytes()


def test_missing_scheduler_siblings_are_installed(prefix: _Prefix) -> None:
    """A host provisioned before the siblings existed must be healed, not skipped."""
    _provision(prefix)
    for name in SCHEDULER_SIBLINGS:
        (prefix.bin / name).unlink()

    result = prefix.run()

    assert result.returncode == 0, result.stderr
    for name in SCHEDULER_SIBLINGS:
        assert (prefix.bin / name).read_bytes() == (DEPLOY / name).read_bytes()


def test_check_mode_reports_scheduler_sibling_drift_without_writing(prefix: _Prefix) -> None:
    _provision(prefix)
    _stale_scheduler_siblings(prefix)

    result = prefix.run("--check")

    assert result.returncode == 1
    for name in SCHEDULER_SIBLINGS:
        assert name in result.stdout
        assert (prefix.bin / name).read_text(encoding="utf-8") == f"# stale {name}\n"


def test_installed_scheduler_help_runs_isolated_without_repo_pythonpath(prefix: _Prefix, tmp_path: Path) -> None:
    """The installed trio must import from the install dir alone, no repo PYTHONPATH."""
    _provision(prefix)
    assert prefix.run().returncode == 0

    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    result = subprocess.run(
        [sys.executable, str(prefix.bin / "runner-scheduler"), "--help"],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        check=False,
        timeout=60,
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


def test_installer_installs_scheduler_siblings() -> None:
    src = (DEPLOY / "install-runner-maintenance.sh").read_text(encoding="utf-8")
    for name in SCHEDULER_SIBLINGS:
        assert f'${{SCRIPT_DIR}}/{name}" /usr/local/bin/{name}' in src
