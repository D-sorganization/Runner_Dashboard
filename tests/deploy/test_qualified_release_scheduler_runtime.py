"""The scheduler's sibling modules must travel with every installed copy (#5128).

``deploy/runner-scheduler.py`` imports ``runner_target_contract`` and
``runner_scheduler_host_pressure`` from its own directory. The qualified-release
deployer copied only ``runner-scheduler.py`` into
``/opt/runner-dashboard-qualified/releases/<version>-<commit>/``, so the unit died
with ``ModuleNotFoundError`` on a release-managed host.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from bash_host import BASH, SKIP_REASON, as_bash_path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
RUNTIME_LIBRARY = DEPLOY / "qualified-release-runtime-lib.sh"
SCHEDULER = DEPLOY / "runner-scheduler.py"
SIBLING_MODULES = ("runner_target_contract.py", "runner_scheduler_host_pressure.py")

pytestmark = pytest.mark.skipif(BASH is None, reason=SKIP_REASON)


def _clean_env() -> dict[str, str]:
    """A subprocess environment without the repo root on PYTHONPATH."""
    return {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}


def _invoke_scheduler(scheduler: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(scheduler), "--help"],
        cwd=cwd,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_scheduler_resolves_siblings_from_a_standalone_bin_dir(tmp_path: Path) -> None:
    """The end state every installer must produce: three files, no repo on sys.path."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "runner-scheduler").write_bytes(SCHEDULER.read_bytes())
    for module in SIBLING_MODULES:
        (bin_dir / module).write_bytes((DEPLOY / module).read_bytes())

    result = _invoke_scheduler(bin_dir / "runner-scheduler", tmp_path)

    assert result.returncode == 0, result.stderr
    assert "ModuleNotFoundError" not in result.stderr


_FAKE_PYTHON = """#!/usr/bin/env bash
if [[ "$1" == "-m" && "$2" == "venv" ]]; then
    for last; do :; done
    mkdir -p "$last/bin"
    cp "${BASH_SOURCE[0]}" "$last/bin/python"
    chmod 0755 "$last/bin/python"
    exit 0
fi
echo "3.12"
"""

# Exercises install_root_owned_scheduler_runtime without root, a real Python
# venv or a systemd host: `install` copies, chown is a no-op, and the root
# authority verification is stubbed out because Windows has no root ownership.
_HARNESS = """
set -euo pipefail
source "@RUNTIME_LIBRARY@"
fail() { echo "FAIL: $*" >&2; exit 1; }
journal_event() { :; }
chown() { :; }
install() {
    local is_dir=0 args=()
    while (( $# )); do
        case "$1" in
            -d) is_dir=1; shift ;;
            -o|-g|-m) shift 2 ;;
            *) args+=("$1"); shift ;;
        esac
    done
    local dest="${args[${#args[@]}-1]}"
    if (( is_dir )); then
        mkdir -p "$dest"
    else
        mkdir -p "$(dirname "$dest")"
        cp "${args[0]}" "$dest"
    fi
}
SCHEDULER_PYTHON="@FAKE_PYTHON@"
TRANSACTION_DIR="@TRANSACTION_DIR@"
mkdir -p "$TRANSACTION_DIR"
QUALIFIED_RELEASE_ROOT="@RELEASES@"
QUALIFIED_SCHEDULER_RELEASE="$QUALIFIED_RELEASE_ROOT/1.0-abc1234"
QUALIFIED_SCHEDULER_RUNTIME="$QUALIFIED_SCHEDULER_RELEASE/runtime"
QUALIFIED_SCHEDULER_BIN="$QUALIFIED_SCHEDULER_RELEASE/runner-scheduler.py"
STAGE_DIR="@STAGE@"
verify_root_owned_scheduler_runtime() { :; }
install_root_owned_scheduler_runtime
"""


def _run_install_harness(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    assert BASH
    stage = tmp_path / "stage" / "deploy"
    stage.mkdir(parents=True, exist_ok=True)
    (stage / "runner-scheduler.py").write_bytes(SCHEDULER.read_bytes())
    for module in SIBLING_MODULES:
        (stage / module).write_bytes((DEPLOY / module).read_bytes())
    fake_python = tmp_path / "fake-python"
    fake_python.write_text(_FAKE_PYTHON, encoding="utf-8", newline="\n")
    fake_python.chmod(0o755)

    script = (
        _HARNESS.replace("@RUNTIME_LIBRARY@", as_bash_path(RUNTIME_LIBRARY))
        .replace("@FAKE_PYTHON@", as_bash_path(fake_python))
        .replace("@TRANSACTION_DIR@", as_bash_path(tmp_path / "transaction"))
        .replace("@RELEASES@", as_bash_path(tmp_path / "releases"))
        .replace("@STAGE@", as_bash_path(tmp_path / "stage"))
    )
    return subprocess.run([BASH, "-c", script], capture_output=True, text=True, check=False, timeout=120)


def test_qualified_release_bundles_the_scheduler_siblings(tmp_path: Path) -> None:
    result = _run_install_harness(tmp_path)
    assert result.returncode == 0, result.stderr

    release = tmp_path / "releases" / "1.0-abc1234"
    assert (release / "runner-scheduler.py").is_file()
    for module in SIBLING_MODULES:
        assert (release / module).is_file(), module

    invocation = _invoke_scheduler(release / "runner-scheduler.py", tmp_path)
    assert invocation.returncode == 0, invocation.stderr


def test_qualified_release_reinstall_cleans_up_readonly_candidate(tmp_path: Path) -> None:
    """A matching existing release is reused; its readonly candidate must be removable."""
    first = _run_install_harness(tmp_path)
    assert first.returncode == 0, first.stderr

    second = _run_install_harness(tmp_path)

    assert second.returncode == 0, second.stderr
    assert not (tmp_path / "transaction" / "scheduler-release").exists()
    release = tmp_path / "releases" / "1.0-abc1234"
    assert (release / "runner-scheduler.py").is_file()
    for module in SIBLING_MODULES:
        assert (release / module).is_file(), module
