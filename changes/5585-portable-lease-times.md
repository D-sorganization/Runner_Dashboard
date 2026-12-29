---
issue: 5585
summary: "Preserve issue holders when expiry is unreadable and validate claim, path and work lease timestamps against a shared UTC range."
owner: "codex"
branch: "codex/5585-portable-lease-times"
paths: "backend/coordination/claim_state.py, backend/coordination/lease_expiry.py, backend/lane_exit.py, backend/path_lease_store.py"
---

An unreadable issue deadline produces a null expiry in the holder conflict. Invalid path and work lease times block ownership changes. Check stored timestamps before repairing affected leases.
