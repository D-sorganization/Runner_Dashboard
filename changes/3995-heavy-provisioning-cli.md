---
issue: 3995
summary: "scripts/public_heavy_provisioning_audit.py wires the offline public-heavy auditor into an operator CLI: recomputes the readiness verdict from raw runner-group, repo-visibility and two diagnose-snapshot records, refuses verdict-shaped, malformed, incomplete, truncated and out-of-order inputs, exit 0/1/2; diagnose responses now carry queue_snapshot provenance"
next_step: "Owner runs the admin runner-group registration per docs/runner-labels.md and the new CLI as the acceptance check"
branch: "feat/runner_dashboard-3995-slice-12231345"
paths: "backend/fleet/public_heavy_evidence.py,backend/routers/queue_diagnostics.py,scripts/public_heavy_provisioning_audit.py,tests/test_public_heavy_evidence_3995.py,tests/test_public_heavy_provisioning_audit_cli.py,docs/runner-labels.md"
---
