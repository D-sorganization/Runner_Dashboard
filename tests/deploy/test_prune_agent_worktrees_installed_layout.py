"""The worktree-hygiene CLI must import from the layout ``install-node-self-heal.sh`` creates."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_installed_cli_imports_backend_from_deploy_dir(tmp_path: Path) -> None:
    """Installed copy has no sibling ``backend/``; the unit's deploy dir must supply it."""
    self_heal = tmp_path / ".config" / "runner-dashboard" / "self-heal"
    self_heal.mkdir(parents=True)
    script = shutil.copy(_REPO_ROOT / "deploy" / "prune_agent_worktrees.py", self_heal)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["RUNNER_DASHBOARD_DEPLOY_DIR"] = str(_REPO_ROOT)

    result = subprocess.run(  # noqa: S603
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert "--apply" in result.stdout
