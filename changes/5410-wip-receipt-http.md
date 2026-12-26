---
issue: 5410
summary: "Require explicit HTTP status evidence for WIP receipt reads and reference conflicts. Report unverified cleanup without skipping other owned refs."
branch: "codex/5410-wip-receipt-http"
paths: "backend/staff/wip_gate_live_receipt.py, tests/unit/test_wip_gate_live_receipt_5113.py, tests/unit/test_wip_gate_receipt_worker.py"
---

Enforcement remains advisory. Offline regressions do not replace the live two-host receipt required by #5113.
