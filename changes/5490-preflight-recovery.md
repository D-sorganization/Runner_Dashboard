---
issue: 5490
summary: "Recheck unhealthy provider sessions every five minutes so renewed seats return to the staff board and reviewer pool without a restart."
branch: "codex/5490-preflight-freshness"
paths: "backend/staff/provider_auth_preflight.py,backend/staff/review_metrics.py,tests/unit/test_provider_auth_recovery.py"
---
