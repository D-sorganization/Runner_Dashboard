---
issue: 4251
summary: "Refuse to arm a head whose approval was filed before that commit existed, unless the advance commit changed no content"
---

Gate: `scripts/automerge_guard.arm_auto_merge` now refuses with
`REFUSED pre_head_approval: ...` when the independent PASS it is about to arm on
predates the head commit's committer date, unless the caller names the actual
reviewed commit and it is a verified ancestor of the head with an identical
tree. The gate fails closed: missing/unreadable commit history or an
unparseable approval stamp refuses, and a timestamp-inferred ancestor never
clears it. Rule logic lives in
`shared_scripts/approval_head_freshness.py` (git objects only, no network).

Replayed live case: UpstreamDrift #16967, where review 6441358907 was submitted
2026-12-21T13:48:07Z yet GitHub reports it bound to head `073d1202`, committed
2026-12-21T14:52:26Z, with body naming parent `85b88e53` (tree `adf6f33b` vs head
tree `b47327b9`).

Next step for the reviewer: an arm path that must stay reachable without a PASS
(`require_pass=False` on a non-fleet base) is untested by design here — the gate
only reads the approval the review state actually accepted.
