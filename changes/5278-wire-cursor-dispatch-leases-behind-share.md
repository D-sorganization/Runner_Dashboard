---
issue: 5278
summary: "Wire Cursor dispatch leases behind shared claim_state table with token-fenced release"
---

`backend/coordination/cursor_dispatch_lease.py` previously stored Cursor cloud dispatch leases only in
`PathLeaseStore` (`path_leases.sqlite3`), so a Cursor run and another lane holding the same issue or PR
in `claim_state.issue_claims` could both launch and publish simultaneously. `pre_launch_lease_recheck`
now reserves `(bare_repo, kind, number)` on the shared `claim_state` table first (normalizing
`owner/repo` via `coordination.models.bare_repo`), treats `PathLeaseStore` as a strict mirror (rolling
back a freshly-minted `claim_state` epoch if the mirror conflicts), checks both stores in
`pre_publish_lease_recheck`, and releases owned `claim_state` epochs with the minted `lease_token` so a
late release after expiry + reclaim can never free a successor's lease. When `plan.lease_ritual`
already holds the issue epoch under `expected_staff_session(rec.id)`, `cursor_pre_launch_or_block`
renews that same epoch without self-blocking and leaves final release to the ritual. Remaining for
#5278: retiring the per-host `runner_lease` YAML store and unifying `work_leases` behind one table.
