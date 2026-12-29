---
issue: 5546
summary: "Check the recorded staff claim token inside the Cursor launch transaction so a stale run cannot renew or adopt a newer lease for the same session."
branch: "codex/5546-cursor-staff-epoch"
paths: "backend/coordination/claim_state.py, backend/coordination/cursor_dispatch_lease.py, tests/unit/test_runner_cursor_dispatch_lease.py"
---

A superseded Cursor run is blocked before the path mirror opens or a provider starts. A current but expired reservation can still be reclaimed by the hook. No schema or configuration change.
