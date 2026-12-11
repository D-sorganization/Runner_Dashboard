#!/usr/bin/env bash
# lane-provider-state.sh - POSIX provider-down marker gate for host launchers (#4564).
#
# The hub persists provider-down / rate-limited markers in RD state and the lane
# checkout honours them (backend/coordination/provider_down_markers.py). Launchers
# are the other half of the acceptance line: never spawn a lane on a provider that
# is currently marked down.
#
# Contract (kept in step with provider_down_markers.py):
#   * RUNNER_DASHBOARD_STATE_DIR wins, then RUNNER_DASHBOARD_CONFIG_DIR,
#     then ~/.config/runner-dashboard;
#   * a missing, unreadable or corrupt store fails open - a launch is never blocked
#     by state it cannot read;
#   * only markers whose `until` is in the future block;
#   * provider matching is case-insensitive.
#
# Source this file from a launcher, then call `stop_lane_if_provider_down <provider>`.
# It exits with LANE_EXIT_PROVIDER_DOWN (7, mirroring lane-exit-codes.ps1) and prints
# PROVIDER_DOWN provider=... kind=... until=... on stdout.

LANE_PROVIDER_STATE_FILE="provider-down-markers.json"
LANE_EXIT_PROVIDER_DOWN="${LANE_EXIT_PROVIDER_DOWN:-7}"

lane_provider_state_dir() {
  if [ -n "${RUNNER_DASHBOARD_STATE_DIR:-}" ]; then
    printf '%s\n' "${RUNNER_DASHBOARD_STATE_DIR}"
    return 0
  fi
  if [ -n "${RUNNER_DASHBOARD_CONFIG_DIR:-}" ]; then
    printf '%s\n' "${RUNNER_DASHBOARD_CONFIG_DIR}"
    return 0
  fi
  printf '%s\n' "${HOME:-}/.config/runner-dashboard"
}

lane_provider_python() {
  if command -v python3 >/dev/null 2>&1; then
    printf '%s\n' python3
    return 0
  fi
  if command -v python >/dev/null 2>&1; then
    printf '%s\n' python
    return 0
  fi
  return 1
}

lane_provider_marker_line() {
  # Prints the active marker line for $1; returns 1 when there is none or the
  # store cannot be read (fail open).
  local provider="$1" state_dir file py
  [ -n "$provider" ] || return 1
  state_dir="$(lane_provider_state_dir)"
  file="$state_dir/$LANE_PROVIDER_STATE_FILE"
  [ -f "$file" ] || return 1
  py="$(lane_provider_python)" || return 1
  "$py" - "$file" "$provider" <<'PY'
import json
import math
import sys
import time

path, provider = sys.argv[1], sys.argv[2].strip().lower()
try:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
except (OSError, ValueError):
    sys.exit(1)
if not isinstance(payload, dict) or not isinstance(payload.get("markers"), list):
    sys.exit(1)
now = time.time()
for raw in payload["markers"]:
    if not isinstance(raw, dict):
        continue
    if str(raw.get("provider") or "").strip().lower() != provider:
        continue
    kind = str(raw.get("kind") or "").strip().lower()
    if kind not in ("provider_down", "rate_limited"):
        continue
    try:
        until = float(raw.get("until"))
    except (TypeError, ValueError):
        continue
    if not math.isfinite(until) or until <= now:
        continue
    print(f"PROVIDER_DOWN provider={provider} kind={kind} until={int(until)}")
    sys.exit(0)
sys.exit(1)
PY
}

stop_lane_if_provider_down() {
  # $1 provider id, $2 optional exit code (default LANE_EXIT_PROVIDER_DOWN).
  local provider="$1" code="${2:-$LANE_EXIT_PROVIDER_DOWN}" line
  if line="$(lane_provider_marker_line "$provider")"; then
    printf '%s\n' "$line"
    exit "$code"
  fi
}
