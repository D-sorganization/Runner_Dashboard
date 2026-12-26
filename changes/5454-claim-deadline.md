---
issue: 5454
summary: "Reject operator claim durations that round to zero at writer admission and use the safe default for an ineffective configured duration."
branch: "codex/5454-claim-deadline"
---

Regression coverage includes renewal, reclaim and a writer wait across a clock precision boundary. No API or schema changes.
