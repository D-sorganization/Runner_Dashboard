---
issue: 5637
summary: "Ignore date-only timestamps and UTC conversion overflows when measuring merge-group duration so malformed rows cannot distort valid builds."
next_step: "Verify the read-only batching view after deployment. No workflow or merge queue changes are required."
branch: "codex/5637-group-timing"
paths: "backend/coordination/queue_batching.py,tests/unit/test_queue_batching_boundaries.py"
---
