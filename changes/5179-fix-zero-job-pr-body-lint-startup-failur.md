---
issue: 5179
summary: "Fix zero-job pr-body-lint startup failure: replace public->internal reusable-workflow call with a vendored report-only lint run from this repo's own tree, guarded by the canonical fleet fork guard so fork PRs never reach the self-hosted runner. #5203 policy pass: three distinct verdicts (skipped prerequisite vs advisory warning/waiver vs tool error) via a total Outcome map with unknown-is-error, explicit bash+pipefail on tee steps so tool errors cannot exit 0, payload-free log lines keyed by check/pr/outcome/code ids, and the advisory disposition documented and pinned so the PR-editable workflow is never promoted to a required status check."
---
