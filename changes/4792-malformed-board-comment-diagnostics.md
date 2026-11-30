---
issue: 4792
summary: "coordination: malformed board comment warnings now name the offending comment_id and the exact schema failure, and an informational (message-shaped) malformed comment no longer marks the board read incomplete, so a non-custody typo cannot lock out fleet lane refill; malformed presence/claim/release envelopes still fail closed"
dl_state: "in_review"
next_step: "Independent exact-head review by a non-qwen provider, then arm via automerge_guard"
title: "fix(coordination): name malformed board comments and stop non-custody typos locking out refill"
branch: "qwen/4792-board-comment-diagnostics"
paths: "backend/coordination/board_envelope.py, backend/coordination/board_pagination.py, backend/coordination/board_degraded_reads.py, backend/coordination/board.py, backend/coordination/board_rollover.py"
---

Branch qwen/4792-board-comment-diagnostics; validation: 124 coordination tests pass (tests/unit/test_coordination_comment_diagnostics_4792.py new, 16 tests, all red before the fix), ruff check/format clean, mypy clean on the four touched modules; no blockers.
