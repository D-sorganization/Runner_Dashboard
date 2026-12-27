---
issue: 5485
summary: "Reject issue and PR numbers outside the SQLite integer range before operator claims, job-board operations or claim lookups."
branch: "codex/5485-claim-issue-bounds"
paths: "backend/coordination/claim_keys.py,backend/coordination/claim_state.py,backend/coordination/claims.py,backend/coordination/claims_check_cache.py,backend/coordination/claims_mirror.py,backend/coordination/service.py,backend/coordination/job_board_rows.py,backend/coordination/jobs.py,backend/coordination/models.py,backend/routers/coordination.py,backend/routers/claims_mirror.py,backend/routers/repo_query.py"
---

Invalid requests return 422 before calling Repository Management. Claim queries require decimal digits, so a value such as 1.0 cannot select issue 1. Direct operator calls reject invalid keys before local reads, lease posts or release classification. Boolean and floating-point issue numbers in board sessions cannot create false holds. Text keys cannot read or evict numeric cache entries. Job listings flag malformed issue numbers and keep valid candidates. A claim requires evidence for the requested issue. The job fence store also rejects non-integer keys. The mirror skips invalid PR references without losing valid ones in the same delivery. An invalid issue number during reconciliation preserves the last good cursor for retry. No migration or policy change.
