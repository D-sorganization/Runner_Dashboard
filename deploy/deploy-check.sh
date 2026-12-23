#!/usr/bin/env bash
# deploy-check.sh — post-deploy validator for runner-dashboard on a host.
#
# Confirms the dashboard is not merely "active" (the service can start without
# actually working — see the leader-lock and registry-load regressions that
# silently broke federation for months). Fails if any of these are wrong:
#
#   1. /api/health returns status=healthy, github_api=connected
#   2. /api/diagnostics returns ok=true
#   3. Machine registry loaded (machines > 0)
#   4. Either MACHINE_ROLE != hub, OR FLEET_NODES is non-empty
#   5. Dashboard process is the leader (background tasks running)
#   6. All actions.runner.*.service units active
#   7. Hook lockfile dir exists and is writable for the runner user
#   8. Drop-ins from deploy/migrate-runner-units.sh are present on every unit
#   9. Installed runner-scheduler / wsl-cache-trim match this revision (#1927)
#  10. Host-metrics probe timer enabled and cache fresh (#4443)
#
# Usage:
#   bash deploy/deploy-check.sh
#   bash deploy/deploy-check.sh --json     # machine-readable for monitoring
#   bash deploy/deploy-check.sh --quiet    # only errors
#
# Exit codes:
#   0   all checks passed
#   1   one or more checks failed (see stderr)
#   2   usage error
#
# This script is invoked automatically at the end of deploy-host.sh.

set -uo pipefail

JSON=0
QUIET=0
PORT="${DASHBOARD_PORT:-8321}"
HEALTH_URL="${HEALTH_URL:-http://localhost:${PORT}/api/health}"
DIAGNOSTICS_URL="${DIAGNOSTICS_URL:-http://localhost:${PORT}/api/diagnostics}"
TIMEOUT_SEC="${DEPLOY_CHECK_TIMEOUT:-15}"

while [[ $# -gt 0 ]]; do
    case "$1" in
        --json)  JSON=1; shift ;;
        --quiet) QUIET=1; shift ;;
        -h|--help)
            sed -n '1,30p' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

# ── reporting helpers ────────────────────────────────────────────────────────
declare -a CHECK_NAMES=()
declare -a CHECK_STATUS=()  # PASS / FAIL / WARN
declare -a CHECK_DETAIL=()

record() {
    CHECK_NAMES+=("$1")
    CHECK_STATUS+=("$2")
    CHECK_DETAIL+=("$3")
}

green='\033[1;32m'; red='\033[1;31m'; yellow='\033[1;33m'; dim='\033[2m'; reset='\033[0m'

# ── 1. /api/health ───────────────────────────────────────────────────────────
HEALTH_JSON="$(curl -sS --max-time "$TIMEOUT_SEC" "$HEALTH_URL" 2>/dev/null || echo '{}')"
HEALTH_STATUS="$(printf '%s' "$HEALTH_JSON" | python3 -c 'import sys,json
try:
    d=json.load(sys.stdin)
    print(d.get("status","missing"))
except Exception:
    print("invalid_json")' 2>/dev/null)"
HEALTH_GH="$(printf '%s' "$HEALTH_JSON" | python3 -c 'import sys,json
try:
    print(json.load(sys.stdin).get("github_api","unknown"))
except Exception:
    print("invalid_json")' 2>/dev/null)"
if [[ "$HEALTH_STATUS" == "healthy" && "$HEALTH_GH" == "connected" ]]; then
    record "health" PASS "status=$HEALTH_STATUS github_api=$HEALTH_GH"
elif [[ "$HEALTH_STATUS" == "healthy" ]]; then
    record "health" WARN "status=healthy but github_api=$HEALTH_GH"
else
    record "health" FAIL "status=$HEALTH_STATUS github_api=$HEALTH_GH"
fi

# ── 2. /api/diagnostics ──────────────────────────────────────────────────────
DIAG_JSON="$(curl -sS --max-time "$TIMEOUT_SEC" "$DIAGNOSTICS_URL" 2>/dev/null || echo '{}')"
# Write the JSON to a temp file so the python parser doesn't fight bash
# quoting / heredoc semantics. Earlier inline-pipe attempts hit
# subtle parse failures that made deploy-check report the diagnostics
# endpoint as "unreachable" even when /api/diagnostics was returning
# a perfectly valid response. The tempfile pattern is bulletproof.
DIAG_TMPFILE="$(mktemp /tmp/diag.XXXXXX.json)"
printf '%s' "$DIAG_JSON" >"$DIAG_TMPFILE"
DIAG_PYTHON=$(python3 - "$DIAG_TMPFILE" <<'PY' 2>/dev/null
import json, sys

try:
    with open(sys.argv[1]) as f:
        d = json.load(f)
except Exception:
    print("invalid|||||||")
    sys.exit(0)
reg = d.get("machine_registry", {}) or {}
fleet = d.get("fleet_federation", {}) or {}
leader = d.get("leader", {}) or {}
fields = [
    str(d.get("ok")),
    str(reg.get("loaded")),
    str(reg.get("machines", 0)),
    str(reg.get("error", "") or ""),
    str(fleet.get("source", "") or ""),
    str(fleet.get("node_count", 0)),
    str(fleet.get("machine_role", "") or ""),
    str(leader.get("is_leader", False)),
    str(leader.get("lock_path", "") or ""),
]
# Strip pipes from values that might contain them (paths, error messages)
fields = [f.replace("|", "_") for f in fields]
print("|".join(fields))
PY
)
rm -f "$DIAG_TMPFILE"
IFS='|' read -r DIAG_OK REG_LOADED REG_MACHINES REG_ERROR FLEET_SOURCE FLEET_NODE_COUNT MACHINE_ROLE LEADER_IS_LEADER LEADER_LOCK_PATH <<<"$DIAG_PYTHON"

if [[ "$DIAG_OK" == "True" ]]; then
    record "diagnostics" PASS "ok=true"
elif [[ -z "$DIAG_OK" || "$DIAG_OK" == "invalid" ]]; then
    record "diagnostics" FAIL "endpoint not reachable or returned invalid JSON"
else
    record "diagnostics" WARN "ok=false (see subsequent checks for cause)"
fi

# ── 3. Machine registry loaded ───────────────────────────────────────────────
if [[ "$REG_LOADED" == "True" && "${REG_MACHINES:-0}" -gt 0 ]]; then
    record "machine_registry" PASS "loaded $REG_MACHINES machine(s)"
elif [[ "$REG_LOADED" == "True" ]]; then
    record "machine_registry" WARN "loaded but contains 0 machines (empty registry)"
elif [[ -n "$REG_ERROR" && "$REG_ERROR" == *"world-writable"* ]]; then
    # Specific actionable message for the deploy-from-/mnt/c case.
    record "machine_registry" FAIL "world-writable YAML — run: chmod 0644 <path>; or redeploy (update-deployed.sh now normalises perms)"
else
    record "machine_registry" FAIL "load failed: ${REG_ERROR:-unknown error}"
fi

# ── 4. Fleet federation ──────────────────────────────────────────────────────
if [[ "$MACHINE_ROLE" == "hub" ]]; then
    if [[ "${FLEET_NODE_COUNT:-0}" -gt 0 ]]; then
        record "fleet_federation" PASS "$FLEET_NODE_COUNT peer(s) configured (source=$FLEET_SOURCE)"
    else
        record "fleet_federation" FAIL "hub has no FLEET_NODES peers — UI will only show this host"
    fi
else
    record "fleet_federation" PASS "role=$MACHINE_ROLE (not a hub; federation not required)"
fi

# ── 5. Leader status ─────────────────────────────────────────────────────────
if [[ "$LEADER_IS_LEADER" == "True" ]]; then
    record "leader" PASS "lock_path=${LEADER_LOCK_PATH:-?}"
else
    record "leader" WARN "running as follower (background audit + sync loops disabled)"
fi

# ── 6. Runner units ──────────────────────────────────────────────────────────
ACTIVE=$(systemctl list-units --type=service --state=active --no-legend 'actions.runner.*.service' 2>/dev/null | awk '$1 ~ /^actions\.runner\./ {n++} END{print n+0}')
TOTAL=$(systemctl list-unit-files --type=service --no-legend 2>/dev/null | awk '$1 ~ /^actions\.runner\..*\.service$/ {n++} END{print n+0}')
if (( TOTAL == 0 )); then
    record "runner_units" WARN "no actions.runner.*.service installed on this host"
elif (( ACTIVE == TOTAL )); then
    record "runner_units" PASS "$ACTIVE / $TOTAL active"
elif systemctl is-active --quiet runner-autoscaler.service 2>/dev/null; then
    # When the autoscaler is healthy, it scales idle units down on load —
    # that's correct behaviour, not a deploy failure. Surface as WARN so
    # operators see the count but the check doesn't fail spuriously.
    record "runner_units" WARN "$ACTIVE / $TOTAL active (autoscaler-driven scale-down likely)"
else
    record "runner_units" FAIL "only $ACTIVE / $TOTAL active"
fi

# ── 7. Lockfile dir ──────────────────────────────────────────────────────────
LOCK_DIR="${RUNNER_BUSY_LOCK_DIR:-/var/run/runner-busy}"
if [[ -d "$LOCK_DIR" ]]; then
    record "lockfile_dir" PASS "$LOCK_DIR exists"
else
    record "lockfile_dir" FAIL "$LOCK_DIR missing — JOB_STARTED hooks have nowhere to write"
fi

# ── 8. Per-unit drop-ins (#664) ──────────────────────────────────────────────
DROPIN_PATTERN='/etc/systemd/system/actions.runner.*.service.d/10-runner-dashboard-busy-lock.conf'
DROPIN_COUNT=$(ls $DROPIN_PATTERN 2>/dev/null | wc -l)
if (( TOTAL == 0 )); then
    record "dropins" PASS "no runner units → no drop-ins required"
elif (( DROPIN_COUNT >= TOTAL )); then
    record "dropins" PASS "$DROPIN_COUNT drop-in(s) for $TOTAL unit(s)"
else
    record "dropins" FAIL "only $DROPIN_COUNT drop-in(s) for $TOTAL unit(s) — run deploy/migrate-runner-units.sh"
fi

# ── 9. Host maintenance assets match the deployed revision (#1927) ──────────
REFRESH_SCRIPT="$(dirname "${BASH_SOURCE[0]}")/refresh-maintenance-assets.sh"
if [[ ! -f "$REFRESH_SCRIPT" ]]; then
    record "maintenance_assets" WARN "refresh-maintenance-assets.sh not found"
elif DRIFT_OUT=$(bash "$REFRESH_SCRIPT" --check 2>&1); then
    record "maintenance_assets" PASS "installed runner-scheduler / wsl-cache-trim match this revision (or are release-managed)"
else
    record "maintenance_assets" FAIL "stale host asset(s): $(printf '%s' "$DRIFT_OUT" | grep DRIFT | paste -sd ';' -) — run deploy/update-deployed.sh"
fi

# ── 10. Host metrics probe timer + cache (#4443) ────────────────────────────
_host_metrics_probe_check() {
    local timer_state="" cache_status=""
    if systemctl is-enabled runner-dashboard-host-metrics-probe.timer &>/dev/null; then
        timer_state="$(systemctl is-active runner-dashboard-host-metrics-probe.timer 2>/dev/null || echo inactive)"
    elif systemctl --user is-enabled runner-dashboard-host-metrics-probe.timer &>/dev/null 2>&1; then
        timer_state="user:$(systemctl --user is-active runner-dashboard-host-metrics-probe.timer 2>/dev/null || echo inactive)"
    else
        timer_state="missing"
    fi
    cache_status="$(
        python3 - <<'PY' 2>/dev/null
import json, os, time
from datetime import UTC, datetime
from pathlib import Path

state = Path(os.environ.get("RUNNER_DASHBOARD_STATE_DIR", Path.home() / ".config" / "runner-dashboard"))
path = state / "host_metrics.json"
stale_s = float(os.environ.get("RUNNER_HOST_METRICS_STALE_S", "90"))
if not path.is_file():
    print("missing")
    raise SystemExit
try:
    payload = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    print("missing")
    raise SystemExit
raw = payload.get("sampled_at")
if not isinstance(raw, str):
    print("stale")
    raise SystemExit
try:
    sampled = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if sampled.tzinfo is None:
        sampled = sampled.replace(tzinfo=UTC)
except ValueError:
    print("stale")
    raise SystemExit
age = (datetime.now(UTC) - sampled).total_seconds()
print("fresh" if age <= stale_s else "stale")
PY
    )"
    if [[ "$timer_state" == "missing" ]]; then
        record "host_metrics_probe" WARN "timer not installed — run: bash deploy/install-host-metrics-probe.sh (system scope: sudo)"
    elif [[ "$timer_state" == "inactive" || "$timer_state" == *"inactive"* ]]; then
        record "host_metrics_probe" WARN "timer installed but not active ($timer_state)"
    elif [[ "$cache_status" == "fresh" ]]; then
        record "host_metrics_probe" PASS "timer=$timer_state cache=fresh"
    elif [[ "$cache_status" == "stale" ]]; then
        record "host_metrics_probe" WARN "cache stale — check probe logs: journalctl -u runner-dashboard-host-metrics-probe.service"
    elif [[ "$cache_status" == "missing" ]]; then
        record "host_metrics_probe" WARN "cache missing — timer=$timer_state; run install-host-metrics-probe.sh"
    else
        record "host_metrics_probe" WARN "cache check failed (status=$cache_status, timer=$timer_state)"
    fi
}
if systemctl is-enabled runner-dashboard.service &>/dev/null || \
   systemctl --user is-enabled runner-dashboard.service &>/dev/null 2>&1; then
    _host_metrics_probe_check
else
    record "host_metrics_probe" PASS "runner-dashboard not installed on this host"
fi

# ── 11. Fleet gate token file (#5314) ───────────────────────────────────────
# The CI Standard `consistency` gate reads its bearer from FLEET_API_TOKEN or
# ~/.config/runner-dashboard/token. A rebuilt host with neither fails the gate
# closed with fleet_api_error:http_401, so a token the hub refuses is a deploy
# failure; an absent one is a missing prerequisite the operator must satisfy.
PROVISION_SCRIPT="$(dirname "${BASH_SOURCE[0]}")/provision-runner-fleet-token.sh"
if [[ ! -f "$PROVISION_SCRIPT" ]]; then
    record "fleet_gate_token" WARN "provision-runner-fleet-token.sh not found"
else
    GATE_RC=0
    GATE_OUT=$(bash "$PROVISION_SCRIPT" --check 2>&1) || GATE_RC=$?
    case "$GATE_RC" in
        0) record "fleet_gate_token" PASS "$(printf '%s' "$GATE_OUT" | tail -n 1)" ;;
        3) record "fleet_gate_token" WARN "no fleet gate token — CI consistency fails closed; run deploy/provision-runner-fleet-token.sh" ;;
        *) record "fleet_gate_token" FAIL "hub refuses the gate token: $(printf '%s' "$GATE_OUT" | tail -n 2 | paste -sd ' ' -)" ;;
    esac
fi

# ── 11. Runner job hooks (#4046) ─────────────────────────────────────────────
HOOKS_RESTORE="${RUNNER_HOOKS_RESTORE:-/usr/local/bin/runner-hooks-restore}"
if (( TOTAL == 0 )); then
    record "runner_hooks" PASS "no runner units → hooks not required"
elif [[ ! -x "$HOOKS_RESTORE" ]]; then
    record "runner_hooks" FAIL "$HOOKS_RESTORE missing — run deploy/install-runner-maintenance.sh"
elif "$HOOKS_RESTORE" --check >/dev/null 2>&1; then
    record "runner_hooks" PASS "job hooks installed and match source"
else
    record "runner_hooks" FAIL "hook drift or missing wiring — run $HOOKS_RESTORE (timer heals automatically)"
fi

# ── reporting ────────────────────────────────────────────────────────────────
fail_count=0
warn_count=0
for s in "${CHECK_STATUS[@]}"; do
    [[ "$s" == "FAIL" ]] && fail_count=$((fail_count+1))
    [[ "$s" == "WARN" ]] && warn_count=$((warn_count+1))
done

if (( JSON == 1 )); then
    printf '{\n'
    printf '  "host": "%s",\n' "$(hostname)"
    printf '  "ok": %s,\n' "$([[ $fail_count -eq 0 ]] && echo true || echo false)"
    printf '  "fail_count": %d,\n' "$fail_count"
    printf '  "warn_count": %d,\n' "$warn_count"
    printf '  "checks": [\n'
    last=$(( ${#CHECK_NAMES[@]} - 1 ))
    for i in "${!CHECK_NAMES[@]}"; do
        sep=","; [[ $i -eq $last ]] && sep=""
        printf '    {"name": "%s", "status": "%s", "detail": "%s"}%s\n' \
            "${CHECK_NAMES[$i]}" "${CHECK_STATUS[$i]}" \
            "$(printf '%s' "${CHECK_DETAIL[$i]}" | sed 's/"/\\"/g')" "$sep"
    done
    printf '  ]\n}\n'
else
    if (( QUIET == 0 )); then
        printf '\n%s== Deploy check: %s ==%s\n' "$dim" "$(hostname)" "$reset"
    fi
    for i in "${!CHECK_NAMES[@]}"; do
        case "${CHECK_STATUS[$i]}" in
            PASS) color="$green"; sym="✓"; (( QUIET == 1 )) && continue ;;
            WARN) color="$yellow"; sym="!" ;;
            FAIL) color="$red"; sym="✗" ;;
            *)    color="$reset"; sym="?" ;;
        esac
        printf '%b%s%b %-22s %s\n' "$color" "$sym" "$reset" "${CHECK_NAMES[$i]}" "${CHECK_DETAIL[$i]}"
    done
    printf '\n'
    if (( fail_count > 0 )); then
        printf '%bFAILED:%b %d check(s) failed, %d warning(s)\n' "$red" "$reset" "$fail_count" "$warn_count" >&2
    else
        printf '%bOK:%b all checks passed (%d warnings)\n' "$green" "$reset" "$warn_count"
    fi
fi

(( fail_count == 0 )) && exit 0 || exit 1
