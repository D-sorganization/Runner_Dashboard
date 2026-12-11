"""Regression tests for #5128: runner-scheduler must always resolve its siblings.

``deploy/runner-scheduler.py`` imports ``runner_target_contract`` and
``runner_scheduler_host_pressure`` from its own directory. Every install path
must therefore place those modules beside the scheduler, and a standalone copy
must fall back to the deployed dashboard tree instead of dying with
``ModuleNotFoundError``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
SCHEDULER = DEPLOY / "runner-scheduler.py"
SCHEDULER_SIBLINGS = ("runner_target_contract.py", "runner_scheduler_host_pressure.py")


def _install_standalone_scheduler(bin_dir: Path) -> Path:
    """A scheduler copied to a bin directory, as an installer may leave it."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    installed = bin_dir / "runner-scheduler"
    shutil.copyfile(SCHEDULER, installed)
    return installed


def _deploy_tree(root: Path) -> Path:
    """A dashboard deploy tree holding the scheduler's sibling modules."""
    deploy = root / "deploy"
    deploy.mkdir(parents=True, exist_ok=True)
    for name in SCHEDULER_SIBLINGS:
        shutil.copyfile(DEPLOY / name, deploy / name)
    return deploy


def _run_scheduler(installed: Path, tmp_path: Path, **env_extra: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    for key in ("RUNNER_DASHBOARD_DEPLOY_DIR", "RUNNER_ROOT"):
        env.pop(key, None)
    env.update(env_extra)
    return subprocess.run(
        [sys.executable, str(installed), "--help"],
        capture_output=True,
        text=True,
        cwd=str(tmp_path),
        env=env,
        check=False,
        timeout=60,
    )


def test_standalone_scheduler_falls_back_to_deploy_dir_override(tmp_path: Path) -> None:
    """An env-named deploy tree is enough; the bin directory holds only the scheduler."""
    installed = _install_standalone_scheduler(tmp_path / "bin")
    deploy = _deploy_tree(tmp_path / "release")

    result = _run_scheduler(
        installed,
        tmp_path,
        RUNNER_DASHBOARD_DEPLOY_DIR=str(deploy),
        RUNNER_ROOT=str(tmp_path / "empty-runner-root"),
    )

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


def test_standalone_scheduler_falls_back_to_live_dashboard_deploy(tmp_path: Path) -> None:
    """Without an override, resolve <RUNNER_ROOT>/dashboard/deploy (the live release)."""
    installed = _install_standalone_scheduler(tmp_path / "bin")
    runner_root = tmp_path / "actions-runners"
    _deploy_tree(runner_root / "dashboard")

    result = _run_scheduler(installed, tmp_path, RUNNER_ROOT=str(runner_root))

    assert result.returncode == 0, result.stderr
    assert "usage:" in result.stdout


def test_standalone_scheduler_without_siblings_or_fallback_still_fails_loudly(tmp_path: Path) -> None:
    """The fallback must not mask a host that has no copy of the modules at all."""
    installed = _install_standalone_scheduler(tmp_path / "bin")

    result = _run_scheduler(installed, tmp_path, RUNNER_ROOT=str(tmp_path / "empty-runner-root"))

    assert result.returncode != 0
    assert "ModuleNotFoundError" in result.stderr


def test_installer_smoke_checks_the_standalone_scheduler_import() -> None:
    """install-runner-maintenance.sh must fail if the installed copy cannot import."""
    src = (DEPLOY / "install-runner-maintenance.sh").read_text(encoding="utf-8")
    assert '"${SCHEDULER_PYTHON}" /usr/local/bin/runner-scheduler --help' in src


def test_qualified_release_runtime_installs_and_verifies_scheduler_siblings() -> None:
    """The qualified release dir is another install path: it needs the siblings too."""
    text = (DEPLOY / "qualified-release-runtime-lib.sh").read_text(encoding="utf-8")
    for name in SCHEDULER_SIBLINGS:
        assert f'"${{STAGE_DIR}}/deploy/{name}"' in text
        assert f'"${{candidate}}/{name}"' in text
        assert f'"${{QUALIFIED_SCHEDULER_RELEASE}}/{name}"' in text
