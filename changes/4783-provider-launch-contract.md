---
issue: 4783
summary: "Cross-host provider-launch contract tests lock executable names, per-provider permission flags and plan-model rejection; the #1586 Qwen bypass carve-out is now positional"
dl_state: "in_review"
next_step: "Independent exact-head review from a non-Qwen lane, then arm"
owner: "qwen-og-rd-4783-repair"
branch: "qwen/rd-4783-provider-contract"
---

Adds tests/unit/test_provider_launch_contract_4783.py and narrows unattended_argv_bypass_flags so Qwen only excuses yolo in the --approval-mode slot; --yolo stays a bypass. Each adapter now declares its permission gate (ProviderAdapter.permission_gate_flag, built from PERMISSION_GATE_FLAGS) and build_command refuses to render an argv that lost it. Verified locally with pytest (contract, staff and topology gates) and ruff/mypy on the touched files.
