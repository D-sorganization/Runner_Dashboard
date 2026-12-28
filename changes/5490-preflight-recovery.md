---
issue: 5490
summary: "Retry failed or unhealthy provider checks after five minutes and prevent slow startup checks from overwriting newer results in the staff board and reviewer pool."
branch: "codex/5490-preflight-freshness"
paths: "backend/staff/provider_auth_preflight.py,backend/staff/review_metrics.py,tests/unit/test_provider_auth_recovery.py"
---
