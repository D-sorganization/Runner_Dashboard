#!/usr/bin/env bash
# provision-runner-fleet-env.sh — give CI jobs a fleet bearer (#5314).
#
# The CI Standard consistency gate runs fleetctl, which authenticates only from
# FLEET_API_TOKEN in the job environment. This writes the root-only
# EnvironmentFile that the migrate-runner-units.sh drop-ins load.
#
# Input, from the host secret store (~/.config/runner-dashboard/env):
#   RUNNER_FLEET_API_TOKEN  dedicated CI credential. Every job on the host can
#                           read it, so never reuse an agent's personal token.
#   RUNNER_FLEET_API_URL    optional; defaults to HUB_URL, then the local dashboard.
#
# Exits non-zero unless both gate endpoints return 200. A credential is verified
# before it is written, so a bad one never replaces a working file. Token values
# are never printed or passed in argv. Hosts without runner units are skipped.
#
# Usage: sudo FLEET_SECRETS_FILE=<path> deploy/provision-runner-fleet-env.sh

set -euo pipefail

FLEET_SECRETS_FILE="${FLEET_SECRETS_FILE:-$HOME/.config/runner-dashboard/env}"
RUNNER_FLEET_ENV_FILE="${RUNNER_FLEET_ENV_FILE:-/etc/runner-dashboard/runner-fleet.env}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
GATE_ENDPOINTS=(/api/coordination/briefing /api/v1/memory/context-pack)

log() { printf 'provision-runner-fleet-env: %s\n' "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# read_var <file> <key> — last assignment wins, as in systemd; one quote pair is dropped.
read_var() {
    [[ -f "$1" ]] || return 0
    sed -n "s/^$2=//p" "$1" | tail -n 1 | tr -d '\r' \
        | sed -E "s/^[[:space:]]+//; s/[[:space:]]+\$//; s/^\"(.*)\"\$/\1/; s/^'(.*)'\$/\1/"
}

units="$("$SYSTEMCTL" list-unit-files --type=service --no-legend)" || die "cannot list systemd units"
if ! grep -qE '^actions\.runner\..*\.service' <<<"$units"; then
    log "no actions.runner.*.service units — no fleet credential needed"
    exit 0
fi

token="$(read_var "$FLEET_SECRETS_FILE" RUNNER_FLEET_API_TOKEN)"
url="$(read_var "$FLEET_SECRETS_FILE" RUNNER_FLEET_API_URL)"
url="${url:-$(read_var "$FLEET_SECRETS_FILE" HUB_URL)}"
# With no configured credential, re-verify what an earlier run provisioned.
token="${token:-$(read_var "$RUNNER_FLEET_ENV_FILE" FLEET_API_TOKEN)}"
url="${url:-$(read_var "$RUNNER_FLEET_ENV_FILE" FLEET_API_URL)}"
url="${url:-http://127.0.0.1:8321}"
url="${url%/}"

[[ -n "$token" ]] || die "RUNNER_FLEET_API_TOKEN is not set in ${FLEET_SECRETS_FILE}; mint a dedicated CI" \
    "principal's token, run 'bash deploy/configure-env-vars.sh set RUNNER_FLEET_API_TOKEN', then re-run the deploy"
[[ "$token" =~ ^[A-Za-z0-9._~+/=-]+$ ]] || die "RUNNER_FLEET_API_TOKEN contains characters a bearer cannot carry"
[[ "$url" =~ ^https?://[A-Za-z0-9._:/-]+$ ]] || die "fleet API URL is not a plain http(s) URL"

for path in "${GATE_ENDPOINTS[@]}"; do
    # The header goes through stdin so the token never appears in the process list.
    status="$(printf 'header = "Authorization: Bearer %s"\n' "$token" \
        | curl --config - --silent --output /dev/null --write-out '%{http_code}' \
            --max-time 30 --retry 3 --retry-connrefused "${url}${path}")" || true
    [[ "$status" == "200" ]] || die "GET ${url}${path} returned HTTP ${status:-000}, expected 200;" \
        "the consistency gate would fail closed on this host"
done

env_dir="$(dirname "$RUNNER_FLEET_ENV_FILE")"
[[ -d "$env_dir" ]] || install -d -m 0755 "$env_dir"
tmp="$(mktemp "${RUNNER_FLEET_ENV_FILE}.XXXXXX")" # mktemp creates it 0600
trap 'rm -f "$tmp"' EXIT
printf 'FLEET_API_TOKEN=%s\nFLEET_API_URL=%s\n' "$token" "$url" > "$tmp"
mv -f "$tmp" "$RUNNER_FLEET_ENV_FILE"
trap - EXIT
log "verified both gate endpoints; ${RUNNER_FLEET_ENV_FILE} is current (loaded on each unit's next restart)"
