---
issue: 4943
summary: "scorecard utc_day converts an aware timestamp to UTC before taking the calendar day, so one instant lands in a single UTC-day bucket regardless of its offset"
dl_state: "in_review"
next_step: "Independent exact-head review by another provider, then arm via automerge_guard. Do not arm from this lane."
branch: "qwen-desk-3/4943-utc-day-buckets"
---
