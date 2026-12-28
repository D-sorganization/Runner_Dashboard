---
issue: 5490
summary: "Exclude seats past their reported expiry from preferred reviewers, recheck unavailable seats every five minutes without reusing cached CLI refusals and prevent older probes from overwriting newer results."
branch: "codex/5490-preflight-freshness"
paths: "backend/staff/cli_oauth_session.py,tests/unit/test_staff_cli_oauth_session.py,backend/staff/provider_auth_preflight.py,backend/staff/review_metrics.py,tests/unit/test_provider_auth_recovery.py"
---
