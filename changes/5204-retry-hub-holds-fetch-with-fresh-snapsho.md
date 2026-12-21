---
issue: 5204
summary: "Bound hub holds retries by wall time with a validated 45m holds snapshot (stale data is telemetry only), share one monotonic pass deadline across scan/action/receipt while keeping the stricter 11m scan and 13m action limits, and guard run age (not queue wait) with explicit unknown-clock handling."
---
