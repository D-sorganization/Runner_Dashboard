"""Exercise the watchdog's release sweep without touching the host or real systemd."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from bash_host import BASH, SKIP_REASON, as_bash_path

pytestmark = pytest.mark.skipif(BASH is None or os.name == "nt", reason=SKIP_REASON or "Linux symlinks")
SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "node-self-heal.sh"


@pytest.mark.parametrize("phase", ["activating", "system", "locked", "mid-sweep", "idle"])
def test_rollback_target_survives_activation(tmp_path: Path, phase: str) -> None:
    releases = tmp_path / "dashboard-releases"
    for name in ("live", "previous", "rollback"):
        target = releases / name
        target.mkdir(parents=True)
        os.utime(target, (1, 1))
    (tmp_path / "dashboard").symlink_to(releases / "live", target_is_directory=True)
    state = tmp_path / ".config" / "runner-dashboard" / "auto_deploy_state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({"previous_commit": "previous"}), encoding="utf-8")
    if phase == "locked":
        (releases / ".node-auto-deploy.lock").touch()

    # The previous_commit record can lag behind a symlink switch until probes finish.
    stubs = r"""
set -euo pipefail
BASE_DIR="$HOME"
DEPLOY_DIR="$HOME/dashboard"
PYTHON_BIN=python3
healed_actions=()
systemctl() {
  [[ "$*" == *is-active* ]] && return 3
  if [[ "$PHASE" == activating && "$1" == --user ]] || [[ "$PHASE" == system && "$1" != --user ]]; then
    echo activating
  else
    echo inactive
  fi
}
find() {
  if [[ "$PHASE" == mid-sweep ]]; then touch "$RELEASES_DIR/.node-auto-deploy.lock"; fi
  command find "$@"
}
rm() { basename "${!#}"; }
"""
    script = SCRIPT.read_text(encoding="utf-8")
    sweep = script[script.index("# 2. Prune") : script.index("# 2b.")]
    run = subprocess.run(
        [BASH, "-c", stubs + sweep],
        env={**os.environ, "HOME": as_bash_path(tmp_path), "PHASE": phase},
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert run.stdout.splitlines() == (["rollback"] if phase == "idle" else [])
