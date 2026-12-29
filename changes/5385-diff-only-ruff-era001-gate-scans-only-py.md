---
issue: 5385
summary: "Diff-only Ruff ERA001 gate: scans only Python lines a PR or merge-queue entry adds, ships report-only with a config/env per-rule toggle, and carries violation + valid-comment fixtures."
dl_state: "in_review"
next_step: "Owner/different-identity exact-head review, then flip config/era001_gate.json to blocking after the 2-week burn-in."
title: "Diff-only ERA001 commented-out-code gate (report-only burn-in)"
owner: "e2e"
branch: "e2e/5385-era001-diff-gate"
paths: "scripts/ci/check_era001_diff.py,.github/workflows/ci-era001-diff-gate.yml,config/era001_gate.json,tests/scripts/test_check_era001_diff.py,tests/fixtures/era001_gate"
---
