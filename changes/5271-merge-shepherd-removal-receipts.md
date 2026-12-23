---
issue: 5271
summary: "Merge shepherd records one joined receipt per queue removal and allows at most one same-head retry, only for a positively transient fault with green checks, an exact-head pass and no hold; unknown queue faults fail closed."
dl_state: "in_review"
next_step: "Open the PR for #5271 and reconcile exact-head review."
branch: "e2e-5271-merge-shepherd-receipts"
paths: "backend/coordination/merge_shepherd_requeue.py, backend/coordination/merge_shepherd.py"
---
