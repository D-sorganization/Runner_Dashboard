"""The routing-eval CLI script must import its evaluation modules from backend."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from unittest import TestCase

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval_barb_routing.py"
_BACKEND = Path(__file__).resolve().parents[2] / "backend"


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("eval_barb_routing_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class TestEvalBarbRoutingImports(TestCase):
    def test_script_imports_resolve_and_come_from_backend(self) -> None:
        module = _load_script()
        for name in ("run_evaluation", "post_eval_summary_to_board", "EvalSummary"):
            self.assertTrue(hasattr(module, name), f"script is missing imported name {name!r}")
        for name in ("run_evaluation", "post_eval_summary_to_board", "EvalSummary"):
            owner = sys.modules[getattr(module, name).__module__]
            origin = Path(owner.__file__ or "")
            self.assertTrue(
                str(origin.resolve()).startswith(str(_BACKEND.resolve())),
                f"{name} resolved outside backend/: {origin}",
            )
