---
issue: 4783
summary: "Cross-host provider-launch contract tests lock executable names, per-provider permission flags and plan-model rejection; the #1586 Qwen bypass carve-out is now positional"
dl_state: "in_review"
next_step: "Independent exact-head review from a non-Qwen lane, then arm"
owner: "qwen-og-rd-4783-contract-tests"
branch: "qwen/rd-4783-provider-contract"
---

Adds tests/unit/test_provider_launch_contract_4783.py (92 cases) and narrows unattended_argv_bypass_flags so Qwen only excuses yolo in the --approval-mode slot; --yolo stays a bypass. Verified locally with pytest (unit/api/staff sweep) and ruff/mypy on both files on OGLaptop.
