---
issue: 4857
summary: "ISA-18.2 abnormal-condition alarms wake Barb read-only for UpstreamDrift queue starvation and stale changes_requested, and notify operators for holds, quota, and a missing shepherd heartbeat. Repository alarms are scoped to ISA18_PILOT_REPOS (default UpstreamDrift only). The merge shepherd job classifies pulls into compact sweep facts and POSTs them to the hub (POST /api/v1/staff/isa18/sweep, staff.relay.write), where the controller evaluates against the live agent-bus store, the initialized push transport, the BudgetGuard and one state directory. Each pass records a heartbeat before fetching snapshots, reports any preceding gap, and re-arms the latch; delivery is tracked separately from the skip note, so a budget refusal, daily cap, quota inhibit or publish failure keeps the same incident retryable, and the daily wake slot is spent only after the wake publishes."
dl_state: "in_review"
next_step: "Independent exact-head re-review of the repaired head by a non-Qwen provider, then the 1-week pilot."
title: "ISA-18.2 abnormal-condition alarms"
branch: "feat/rd-4857-isa18-abnormal-alarms"
paths: "backend/staff/isa18_abnormal_alarms.py, backend/routers/staff_isa18.py"
---
