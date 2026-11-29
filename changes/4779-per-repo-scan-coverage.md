---
issue: 4779
summary: "Merge shepherd now emits a per-repo scan ledger (outcome, scanned_at, reason for every configured repo) plus an explicit coverage_status, so a pass that could not read Repository_Management, Gasification_Model or Tools_Private reports partial coverage instead of a clean fleet-wide queue."
dl_state: "in_review"
next_step: "Watch the next scheduled Merge shepherd runs: coverage_status should read partial whenever a repo is unreadable, and the step summary table should name every repo with its scanned_at."
owner: "qwen-og-rd-4779-coverage"
branch: "qwen-og-rd-4779/scan-coverage"
---
