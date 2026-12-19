---
issue: 3995
summary: "queue diagnose recomputes the d-sorg-fleet-public-heavy provisioning verdict (provisioned/starved/awaiting_demand) from raw runner/job records via the single bridge assessment, ignoring forged verdict fields; malformed inventory surfaces under errors.provisioning instead of failing the payload"
paths: "backend/queue_job_diagnostic_bridge.py,backend/routers/queue_diagnostics.py,tests/test_queue_job_diagnostic_bridge.py,tests/test_queue_router.py"
---
