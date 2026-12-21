---
issue: 5204
summary: "Bound hub holds retries by wall time with a validated 45m holds snapshot (stale data is telemetry only), share one monotonic pass deadline across the scan and last-repo checks through the single ScanBudget adapter while keeping the stricter 11m scan and 13m action limits, and gate every pass on a known, acceptable run-age clock: unknown, future-dated and stale time are three separate refusals, so a completed scan exits 0, a stale queue exits 4, an unreadable clock exits 5 and a clock ahead of now exits 6 (never 0), and each guard, timeout (never 'cancelled'), late transport answer and zero-action pass is recorded for health consumers."
---
