---
issue: 5166
summary: "host_health gauge publishes the Windows-host memory/CPU snapshot when a second cache read is degraded or just stale, and rejects bool, NaN and out-of-range percents"
paths: "backend/host_health.py,tests/unit/test_host_health_windows_snapshot.py"
---
