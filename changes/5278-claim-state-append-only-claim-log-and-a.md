---
issue: 5278
summary: "claim_state: append-only claim log and a recomputed epoch-lineage audit"
---

`claim_state.issue_claims` (the durable claim table behind `POST /api/coordination/claims`) already
had the atomic upsert and derived expiry that #5278 asks of the shared lease table, but it kept no
claim log: a refused claim or a fenced release left no durable per-key record, so the epoch invariant
could not be audited from the table. Every acquire and release decision, accepted or rejected, now
appends one entry to `claim_decisions` inside the same transaction, recording the caller, the epoch as
read, the epoch the decision produced, the predecessor it replaced and the holder it abandoned.
`ClaimStateStore.claim_log` reads a key's decisions oldest-first under the same limit contract as
`path_lease_store` (int in 1..1000), and `verify_claim_lineage` recomputes the verdict from those rows:
one mint per predecessor epoch, epochs rising by one from the lineage's first epoch, and no accepted
write naming an epoch the log never minted. A forged or rewritten entry is therefore reported instead
of trusted.

A database that predates the log seeds one `baseline` entry per existing claim row when the table is
created, so healthy pre-upgrade leases are not reported as unminted history and the lineage rises by one
from that baseline. The seeding is a one-time upgrade step: a log deleted afterwards leaves no baseline
behind and is still reported as an unminted live epoch. Baseline seeding checks for the table inside
its creation transaction, so concurrent upgraders cannot seed a second baseline, and the lineage audit
reads the log and the live row in one snapshot transaction. The lineage scan pages the whole log, so it never
fabricates violations past one page of entries, and a scan stopped by the hard entry cap is reported
rather than read as clean. Refusals still change no lease state, so holder-visible acquire/release
results are unchanged. Remaining for #5278 (named in the PR body): making the lease token mandatory on
`POST /api/coordination/claims/release` with a hub-side force-release event, and retiring the per-host
`runner_lease` YAML store.
