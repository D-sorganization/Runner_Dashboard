---
issue: 5179
summary: "Fix zero-job pr-body-lint startup failure: replace public->internal reusable-workflow call with a vendored report-only lint run from this repo's own tree, guarded by the canonical fleet fork guard so fork PRs never reach the self-hosted runner."
---
