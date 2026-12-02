---
issue: 4857
summary: "ISA-18.2 abnormal-condition alarms wake Barb read-only for UpstreamDrift queue starvation and stale changes_requested, and notify operators for holds, quota, and a missing shepherd heartbeat. Repository alarms are scoped to ISA18_PILOT_REPOS (default UpstreamDrift only). Each pass records a heartbeat before fetching snapshots, reports any preceding gap, and re-arms the latch."
dl_state: "in_review"
next_step: "Independent exact-head re-review of the repaired head, then the 1-week pilot."
title: "ISA-18.2 abnormal-condition alarms"
branch: "feat/rd-4857-isa18-abnormal-alarms"
paths: "backend/staff/isa18_abnormal_alarms.py"
---
