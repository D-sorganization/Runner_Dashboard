---
issue: 5170
summary: "Merge Shepherd: scale per-repo scan window by open PR count (90s + 4s/PR over 10, cap 300s) and tolerate budget-partial scans when at least one repo fully scanned"
paths: "scripts/merge_shepherd_pass.py,tests/unit/test_merge_shepherd_main.py"
---
