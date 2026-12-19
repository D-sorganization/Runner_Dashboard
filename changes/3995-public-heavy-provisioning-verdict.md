---
issue: 3995
summary: "queue diagnose recomputes the d-sorg-fleet-public-heavy provisioning verdict from raw runner/job records (ignoring forged verdict fields) and rejects malformed inventory types"
paths: "backend/queue_job_diagnostic_bridge.py,tests/test_queue_job_diagnostic_bridge.py"
---
