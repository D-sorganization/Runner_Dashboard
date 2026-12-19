"""Regression (#5182): deploy scripts must import on Python 3.10.

datetime.UTC was added in 3.11; a 3.10 host runs, so any
``from datetime import UTC`` in deploy/*.py dies with ImportError there.
The supported spelling is ``timezone.utc``.
"""

from __future__ import annotations

import datetime
import importlib.util
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy"
_UTC_IMPORT = re.compile(r"^from datetime import .*\bUTC\b")


def _utc_importers() -> list[str]:
    offenders: list[str] = []
    for path in sorted(DEPLOY.glob("*.py")):
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            if _UTC_IMPORT.match(line.strip()):
                offenders.append(f"{path.name}:{lineno}")
    return offenders


def test_no_deploy_script_imports_datetime_utc() -> None:
    assert _utc_importers() == []


def test_runner_scheduler_modules_import_and_expose_timezone_utc() -> None:
    for name, filename in (
        ("runner_scheduler_host_pressure_py310", "runner_scheduler_host_pressure.py"),
        ("runner_target_contract_py310", "runner_target_contract.py"),
        ("runner_scheduler_py310", "runner-scheduler.py"),
    ):
        spec = importlib.util.spec_from_file_location(name, DEPLOY / filename)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        assert module.UTC is datetime.timezone.utc  # noqa: UP017
