---
issue: 5486
summary: "Reject job heartbeat replies if the verified lease expired or changed while waiting for the remote response or the SQLite writer lock."
branch: "codex/5486-heartbeat-write-fence"
paths: "backend/coordination/job_board_lease.py,backend/coordination/job_board_rows.py,tests/unit/test_job_heartbeat_expiry_4598.py"
---

The check runs inside the local write transaction. It cannot recall a remote heartbeat that has already been posted.
