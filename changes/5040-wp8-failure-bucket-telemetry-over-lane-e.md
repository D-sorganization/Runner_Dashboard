---
issue: 5040
summary: "WP8: failure-bucket telemetry over lane exits - bucket_for_exit_code classifier (exit 55 wall_time_abort, 53 turn_limit_abort per Dec 8 audit, catch-all other_failure), LaneExitService.failure_buckets windowed aggregate with canonical zero-filled buckets, and GET /api/coordination/lane-exit/failure-buckets bearer-gated read; openapi.json snapshot regenerated"
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via merge queue"
branch: "oc/rd-5040-failure-buckets"
paths: "backend/lane_exit.py,tests/unit/test_lane_failure_buckets_5040.py,frontend/src/lib/openapi.json"
---
