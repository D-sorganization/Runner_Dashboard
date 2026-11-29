---
issue: 4547
summary: "Merge shepherd classifies gh's truncated-response body (`unexpected end of JSON input`) as transport weather and raises the per-repo fetch budget to three attempts, so one continuing gateway event stops reddening main; access denials stay single-attempt and an exhausted budget stays fatal."
dl_state: "in_review"
next_step: "Watch scheduled Merge shepherd runs on main: the `D-sorganization/UpstreamDrift: unexpected end of JSON input` entry in summary.errors should stop appearing, and fetch_retries should show attempts=3 recoveries instead of fatal errors."
owner: "qwen-fix-rd-4547-oglaptop"
branch: "qwen-fix-rd-4547/shepherd-fetch-weather"
---
