---
issue: 4547
summary: "Retry transient gh fetch failures per repo in the merge shepherd read, so one 502/504 blip no longer decides a pass and inaccessible_repos stops reporting propagation noise as a missing app install."
dl_state: "in_review"
next_step: "Watch scheduled Merge shepherd runs: inaccessible_repos should stop flipping between runs and fetch_retries should quantify UpstreamDrift's 504 persistence."
owner: "qwen-oglaptop-1"
branch: "qwen/4547-shepherd-fetch-retry"
---
