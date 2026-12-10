---
issue: 5079
summary: "Merge shepherd Queue SLO block now reports oldest queued PR age, hub hold-read availability (ok/stale/missing) and 7-repo scan coverage with last complete fleet scan; aggregate_ok is false whenever any input is red so a green number cannot mask a hold-read timeout or partial sweep"
next_step: "Watch the next scheduled Merge shepherd run: queue_slo.masked_reasons should be non-empty whenever holds are unavailable or fewer than 7 repos were scanned"
---
