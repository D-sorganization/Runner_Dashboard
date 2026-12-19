---
issue: 5170
summary: "Merge Shepherd: scale per-repo scan window by open PR count (90s + 4s/PR over 10, cap 300s), reserve a base window for later repos on renewal/stretch, exit 3 (not 0) on any partial coverage, escalate to 1 after 3 consecutive cuts of one repo"
paths: "scripts/merge_shepherd_pass.py,scripts/check_merge_shepherd_24h.py,tests/unit/test_merge_shepherd_main.py,tests/unit/test_check_merge_shepherd_24h.py"
---
