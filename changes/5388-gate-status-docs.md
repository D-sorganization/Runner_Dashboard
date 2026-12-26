---
issue: 5388
summary: "docs/branch-protection.md now renders its merge-gate table from config/required_status_checks_policy.json joined to .github/workflows via scripts/render_gate_status_table.py (--write/--check, --report-only with --enforce per-rule promotion); the eight policy contexts replace the drifted four-check hand list and the stale up-to-date-branch claim."
dl_state: "in_review"
next_step: "Merge PR, then promote generated-table-current with --enforce once a lane has run the report-only CI step clean for a day"
title: "Generate the CI gate-status table from workflow config"
branch: "e2e/5388-gate-status-table"
paths: "docs/branch-protection.md, scripts/render_gate_status_table.py, tests/docs/test_gate_status_doc.py, .github/workflows/ci-standard.yml"
---
