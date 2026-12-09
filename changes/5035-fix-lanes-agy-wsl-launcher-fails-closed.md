---
issue: 5035
summary: "fix(lanes): AGY WSL launcher fails closed on Windows-interop gh transport (the audited pipe-hang vector) and Ollama Cloud lane defaults widen 15m/60 turns to 30m/90 after Dec 8 exit-55/53 abort evidence; SubQ wall-time raise stays with WP2 checkpointing per panel rec 4"
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via merge queue"
branch: "oc/rd-5035-agy-wsl-caps"
paths: "scripts/launchers/launch-agy-lane.ps1,scripts/launchers/launch-ollama-cloud-lane.ps1,tests/unit/test_lane_launchers_5035.py"
---
