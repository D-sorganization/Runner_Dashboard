---
issue: 4968
summary: "fleet-cli-session-inventory.ps1 probe now answers with a rows/skips envelope, reads every session file FileShare.ReadWrite (incl. prompt.txt and the reconcile re-read), and turns live-state missing/unreadable/invalid state files, empty or envelope-less payloads and non-zero exits into probe_warnings so a partial probe can never report 0 Desk Qwen lanes and refresh the snapshot; the script doc header also stops claiming to be the unrelated SSH fleet-cli-inventory.ps1, which is what made Anti-Phantom Rule 3 reject this PR"
dl_state: "in_review"
next_step: "independent exact-head review of the PR; close #4968 citing the merged PR"
branch: "qwen-desk-5/4968-probe-lane-drops"
paths: "scripts/fleet-cli-session-inventory.ps1,tests/unit/test_fleet_cli_inventory_probe.py"
---
