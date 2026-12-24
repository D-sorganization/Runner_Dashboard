---
issue: 2855
summary: "Run credential mints (run-token and run-jwt) now also require the presenting fleet node to be the machine that runs the run: a foreign, missing or malformed node name is a 403 before any mint. Hub-local runs are unchanged."
branch: "feat/repository_management-2855-slice-12241405"
paths: "backend/staff/fleet_run_mint_policy.py,backend/routers/fleet_run_token.py,backend/routers/run_jwt.py"
---
