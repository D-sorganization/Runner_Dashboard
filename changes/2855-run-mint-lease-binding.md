---
issue: 2855
summary: "Fleet run credential minting (run-token and run-jwt) now passes one shared policy gate: active run with its own lease session, caller bound to the run, non-admin lease principal, repository inside the role repo list; every denial is a 403 before minting."
branch: "claude/2855-run-token-lease-scope"
paths: "backend/staff/fleet_run_mint_policy.py,backend/routers/fleet_run_token.py,backend/routers/run_jwt.py"
---
