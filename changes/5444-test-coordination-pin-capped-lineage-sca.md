---
issue: 5444
summary: "coordination: a capped lineage scan skips the durable-row comparison (#5444)"
---

`verify_claim_lineage` fail-closes when the claim-log scan hits the hard entry cap, but the live-row
comparison still ran against the truncated mint set: a key whose current epoch was minted beyond the
cap was reported with a fabricated "live row token N was never minted" violation beside the
incomplete-scan message. The durable-row comparison is now skipped when the scan is capped — a
truncated prefix cannot establish that an epoch was never minted — so a cap-truncated log reports the
incomplete-scan violation only. The #5444 test in
`tests/coordination/test_claim_state_lease_log_5278.py` pins this with four epochs (three superseded,
the fourth still held beyond a cap of two): it asserts the exact cap message is the only violation,
the audit is inconsistent, and the same history audits clean uncapped. Killing either the fail-closed
branch or the capped guard fails the test.
