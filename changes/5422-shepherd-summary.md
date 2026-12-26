---
issue: 5422
summary: "Require standalone scan-summary rows before crediting Markdown evidence in the 24-hour Merge Shepherd checker."
next_step: "Verify sustained scheduled coverage separately under #5367."
branch: "codex/5422-shepherd-summary"
paths: "scripts/check_merge_shepherd_24h.py,scripts/merge_shepherd_pass.py,tests/unit/test_shepherd_scan_evidence_5398.py"
---

The JSON ledger remains authoritative. Offline coverage tests include logs from the step-summary renderer, escaped pipes and unrelated tables.
