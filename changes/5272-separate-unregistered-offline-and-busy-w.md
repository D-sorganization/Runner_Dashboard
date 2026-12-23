---
issue: 5272
summary: "Separate unregistered, offline and busy wait reasons from label mismatch in the queued-job classifier, and skip classification when the runner inventory snapshot is unavailable."
paths: "shared_scripts/queued_job_diagnostic.py,backend/queue_job_diagnostic_bridge.py,backend/routers/queue_diagnostics.py"
---
