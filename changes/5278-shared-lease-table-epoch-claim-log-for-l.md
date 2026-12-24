---
issue: 5278
summary: "shared lease table epoch + claim log for lane claims"
---

`PathLeaseStore` (the shared table designated in #5279) now keeps one never-deleted row per
`(repo, scope)` with a monotonic per-key epoch, an append-only `path_lease_log`, a compare-and-set
mint (`expect_epoch`) and `(owner, run_id)` fencing, so two lanes of one holder cannot both claim a
live key, expired leases are reclaimed only by minting epoch+1, and stale reads or late tokens can
neither double-claim nor free a newer generation. Expiry is derived on read; `prune_expired` is a
compatibility no-op. Remaining for #5278 (named in PR body): retiring the per-host `runner_lease`
YAML files, serving this table hub-side across hosts, and wiring the other claim stores behind it.
