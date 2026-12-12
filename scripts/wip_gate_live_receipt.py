"""CLI entry point for the live WIP-gate receipt harness (#5113).

Delegates to ``backend/staff/wip_gate_live_receipt.py``; refuses to run (exit 2)
unless ``WIP_GATE_LIVE_RECEIPT=1`` is set. Enforcement stays advisory.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from staff.wip_gate_live_receipt import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
