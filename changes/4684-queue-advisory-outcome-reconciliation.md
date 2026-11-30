---
issue: 4684
summary: "Pair queue-advisory predictions with authoritative CI outcomes so false alarms, missed failures, abstentions, repeat same-head ejections and p95 added latency are computable offline"
---

Operator usage: `python -m scripts.queue_advisory --record-outcome <CI conclusion> --repo <owner/repo> --sha <merge-group-sha>`
appends to the git-ignored `.queue-advisory/queue-outcomes.jsonl`, and `python -m scripts.queue_advisory --reconcile`
prints the guardrail tally. Both stay offline; neither posts a PR comment, opens an issue, nor changes `pre_pr`'s exit
code. `docs/verification/loop1-rd4682.md` still records the Loop 1 `STOP_BEFORE_SHADOW` finding, and the owner/Barb
ruling on the pilot's scope remains outstanding.
