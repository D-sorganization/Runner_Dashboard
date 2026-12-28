---
issue: 5483
summary: "Report lost Cursor claim tokens or mirror lease IDs during run finalization, even when the successor reuses the run name."
branch: "codex/5483-cursor-finalize-lease"
paths: "backend/coordination/cursor_dispatch_lease.py,tests/unit/test_runner_cursor_dispatch_lease.py"
---

Scoped to the final lease check and run history. Dispatch and publication policy are unchanged.
