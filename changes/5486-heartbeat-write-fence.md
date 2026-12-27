---
issue: 5486
summary: "Reject job heartbeat replies if the verified lease expired or changed while waiting for the remote response or the SQLite writer lock."
branch: "codex/5486-heartbeat-write-fence"
paths: "backend/coordination/claim_state.py,backend/coordination/claims.py,backend/coordination/job_board_lease.py,backend/coordination/job_board_rows.py,backend/coordination/jobs.py,tests/unit/test_job_heartbeat_expiry_4598.py"
---

The hub checks both the job and issue deadlines before and after the remote lookup so it can stop an expired heartbeat before posting. An intervening renewal of either record invalidates the snapshot even if the holder and token stay the same. The local write uses the same deadline as claim reads and acquisitions, including for migrated claims without an explicit expiry. For legacy jobs, the last released issue token reveals a claim acquired and released between checks. The transaction rolls back both records if a deadline passes during the writes. The hub cannot recall a remote heartbeat that has already been posted.
