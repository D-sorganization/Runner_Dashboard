---
issue: 5428
summary: "Recheck the shared Cursor claim and mirror generation before launch and unwind fresh reservations on failure."
---

Cursor dispatch now checks the live mirror ID and the shared claim token after the mirror write.
A blocked launch or a store failure unwinds fresh reservations, revokes the run token and finalizes
the worktree. Retries retain existing staff claims and cannot reuse a previous epoch's mirror ID.
