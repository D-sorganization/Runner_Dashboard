---
issue: 4866
summary: "fleet-cli-inventory.ps1 now defaults to a stdin-free gzip+base64 -EncodedCommand transport with ssh -n (OpenSSH stdin EOF hang), keeps the 148-char stdin bootstrap as budget-gated fallback, and gains a Windows PowerShell 5.1 .Arguments fallback for probe start; contract tests cover both transports"
dl_state: "in_review"
next_step: "Independent exact-head review by a non-Qwen provider, then arm via automerge_guard"
branch: "qwen/watch-rd-4866"
paths: "scripts/fleet-cli-inventory.ps1,tests/unit/test_fleet_cli_inventory.py"
---
