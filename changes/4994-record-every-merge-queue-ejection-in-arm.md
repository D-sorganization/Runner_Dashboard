---
issue: 4994
summary: "record every merge-queue ejection in arm-refusals.json and block same-head re-queue"
dl_state: "in_review"
next_step: "Merge the PR."
branch: "claude/rd4994-queue-ejection-ledger"
---

Every `github-merge-queue[bot]` ejection of a PR head is now persisted to
`arm-refusals.json` with `ejected_at`, `head_sha`, `reason` and `recorded_at`,
using the same atomic, shape-preserving writer on both the guard and the
backend side. Both the guard and `requeue_stalled_merges` consult the ledger
and the live timeline before arming or enqueuing, so an unchanged head that
the queue already rejected is refused after a single bot ejection until a new
`headRefOid` is pushed.
