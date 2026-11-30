---
issue: 4773
summary: "Export /api/metrics stall gauges (rd_active_lanes, rd_review_arm_clean_unarmed, rd_review_arm_last_complete_scan_timestamp_seconds, rd_review_arm_escalation_ratio, rd_fleet_merges_1h); review-arm check_stall() now alerts on source_error and escalation storms with queue_depth==0; host_trend_watchdog alerts on already-full flat hosts below the 25 GiB floor (10 GiB for small-volume hosts via RD_WATCHDOG_SMALL_DISK_HOSTS). Exact-head review round: clean_unarmed now counts every evaluated candidate (dispatch-cap and head-moved paths included) and a node without disk telemetry exports no reading instead of a 0-byte full disk."
---
