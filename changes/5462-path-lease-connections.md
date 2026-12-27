---
issue: 5462
summary: "Close the SQLite store after each path lease HTTP request, including rejected claims and invalid queries."
next_step: "After merge and green main CI, verify the deployed SHA on the hub and nodes."
owner: "codex"
branch: "codex/5462-path-lease-connections"
paths: "backend/routers/path_leases.py,tests/test_path_leases_api.py"
---
