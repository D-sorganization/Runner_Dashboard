---
issue: 4888
summary: "Publish a pure shadow agreement summary (agree/disagree/unavailable plus disagreement rate) on the review-arm status surface from the bounded decision journal"
dl_state: "in_review"
next_step: "Merge once checks are green; the playbook stays enabled: false behind the RD#4887/#4897 pilot gate."
branch: "deepseek/rd4888-review-pipeline"
---

Observation only: per-cycle shadow counters are overwritten each cycle, so the pilot
gate needs a stable view over the bounded `_recent` journal. `summarize_shadow` is
pure and order-independent; `disagreement_rate` is `None` until a comparison exists,
and unavailable notes never enter the denominator. No merge gate changes.
