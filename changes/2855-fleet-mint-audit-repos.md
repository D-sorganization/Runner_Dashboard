---
issue: 2855
summary: "Per-mint audit log lines for /api/fleet/run-token and /api/fleet/run-jwt now record the minted repositories alongside run_id, principal, and caller (with boundary validation and no raw token values)."
branch: "feat/repository_management-2855-slice-12242112"
paths: "backend/staff/fleet_run_mint_policy.py,backend/routers/fleet_run_token.py,backend/routers/run_jwt.py"
---
