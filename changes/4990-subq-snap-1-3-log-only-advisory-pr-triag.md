---
issue: 4990
summary: "subq-snap-1.3: log-only advisory PR triage/hold-conflict shadow (backend/coordination/subq_snap_shadow.py) wired into plan_repo_pass via observe_pr; reuses MERGE_SHEPHERD_HOLD_LABELS, normalize_hold_label and pr_title_indicates_hold, surfaces title-only holds the pre-filter cannot see, never changes a decision, fails open, and stays sub-second (tests/unit/test_subq_snap_shadow_4990.py, 30 tests)."
owner: "deepseek-flash"
branch: "deepseek/rd4990-subq-shadow"
paths: "backend/coordination/subq_snap_shadow.py,backend/coordination/merge_shepherd_pass.py,tests/unit/test_subq_snap_shadow_4990.py"
---
