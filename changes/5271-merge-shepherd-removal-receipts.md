---
issue: 5271
summary: "Merge shepherd allows at most one same-head retry, only for a confirmed transient fault with green checks, an exact-head pass and no hold; unknown queue faults fail closed."
dl_state: "in_review"
next_step: "Exact-head review of PR #5276."
branch: "e2e-5271-merge-shepherd-receipts"
paths: "backend/coordination/merge_shepherd_requeue.py, backend/coordination/merge_shepherd.py"
---
