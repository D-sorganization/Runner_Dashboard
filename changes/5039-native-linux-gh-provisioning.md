---
issue: 5039
summary: "feat(deploy): WP4 native Linux gh provisioning path for WSL AGY lanes - deploy/install-fleet-gh.sh gains opt-in --install-real-gh (official gh CLI apt repo registration + apt-get install + post-install runnability check, fail-closed on non-Debian/missing curl/unrunnable install, sudo-aware, default die-on-missing unchanged) so the #5046 AGY launcher pre-flight finally names an actionable provisioning command in its no-gh death message"
dl_state: "in_review"
next_step: "Independent exact-head review, then arm via merge queue"
owner: "ollama"
branch: "oc/rd-5039-native-linux-gh-transport"
paths: "deploy/install-fleet-gh.sh,scripts/launchers/launch-agy-lane.ps1,tests/deploy/test_fleet_gh_native_gh_provisioning_5039.py"
---
