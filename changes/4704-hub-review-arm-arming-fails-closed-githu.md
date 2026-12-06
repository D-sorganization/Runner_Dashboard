---
issue: 4704
summary: "Hub review-arm arming fails closed: GitHubArmer.arm() requires review_passes (None refused), and RDHubPort.arm/arm_head supply the ledger's exact-head approve via Ledger.review_passes (#4807)"
---

- Intake applies the same 72 h exact-head PASS TTL as the armer: an aged-out ledger approve now escalates once (`exact_head_approval_expired`) instead of deciding "arm" on every scan and looping on `no_exact_head_pass` refusals.
