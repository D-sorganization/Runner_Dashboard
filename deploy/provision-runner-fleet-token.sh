#!/usr/bin/env bash
# provision-runner-fleet-token.sh — write the fleet gate token file that runner
# provisioning always forgot (Runner_Dashboard#5314).
#
# The CI Standard `consistency` gate resolves its bearer from the job
# environment (FLEET_API_TOKEN / STAFF_API_TOKEN), then falls back to a file:
# clients/fleet/fleet_run_jwt.py::_bootstrap_token() reads
# $IDENTITY_DIR/token, then $IDENTITY_DIR/fleet-token. Nothing in deploy/ ever
# wrote either file, so every freshly built or rebuilt runner host failed the
# gate closed with `fleet_api_error:http_401` until an operator hand-placed a
# token — and the 401 came back after the next rebuild.
#
# This script is that provisioning step. It writes $IDENTITY_DIR/token (mode
# 600) from a token the host already holds, and only after both gate endpoints
# answer HTTP 200 for it. The token value is never printed or logged.
#
# Contract
#   pre  : at most one source resolves — --from-file, then FLEET_API_TOKEN in
#          the environment, then --principal's own agent-token store entry.
#   post : either $IDENTITY_DIR/token holds a token that returns 200 from both
#          gate endpoints with mode 600, or nothing was written and the exit
#          status says why. No partially written file is ever left behind.
#
# Usage
#   bash deploy/provision-runner-fleet-token.sh --principal agent-grok
#   bash deploy/provision-runner-fleet-token.sh --from-file /path/to/token
#   FLEET_API_TOKEN=svc_... bash deploy/provision-runner-fleet-token.sh
#   bash deploy/provision-runner-fleet-token.sh --check      # verify only
#   bash deploy/provision-runner-fleet-token.sh --dry-run    # plan only
#
# Exit codes
#   0   provisioned and verified, or a working token was already in place
#   1   the token did not verify against both gate endpoints
#   2   usage or input error
#   3   no source token on this host; nothing written, nothing verified
set -Eeuo pipefail

IDENTITY_DIR="${DASHBOARD_IDENTITY_DIR:-${RUNNER_DASHBOARD_TOKEN_DIR:-${HOME}/.config/runner-dashboard}}"
TOKEN_FILE="${IDENTITY_DIR}/token"
API_URL="${FLEET_API_URL:-${HUB_URL:-http://127.0.0.1:8321}}"
PROBE_TIMEOUT_SEC="${FLEET_TOKEN_PROBE_TIMEOUT:-15}"
# Both endpoints the consistency gate calls with this bearer (issue #5314).
GATE_PATHS=("/api/coordination/briefing" "/api/v1/memory/context-pack")

FROM_FILE=""
PRINCIPAL="${RUNNER_FLEET_TOKEN_PRINCIPAL:-}"
MODE="provision"
VERIFY=1
FAILURES=""

say()  { echo "provision-runner-fleet-token: $*"; }
die()  { echo "provision-runner-fleet-token: $*" >&2; exit 2; }

usage() {
    sed -n '1,45p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --from-file) PRINCIPAL=""; FROM_FILE="${2:-}"; shift 2 ;;
        --principal) FROM_FILE=""; PRINCIPAL="${2:-}"; shift 2 ;;
        --api-url) API_URL="${2:-}"; shift 2 ;;
        --check) MODE="check"; shift ;;
        --dry-run) MODE="dry-run"; shift ;;
        --no-verify) VERIFY=0; shift ;;
        -h|--help) usage; exit 0 ;;
        *) die "unknown argument: $1" ;;
    esac
done

[[ -n "${API_URL}" ]] || die "--api-url / FLEET_API_URL must not be empty"

read_token_file() {
    # Read a token file, stripping the trailing newline an env reader expects.
    local path="$1" value=""
    [[ -r "${path}" && -s "${path}" ]] || return 1
    IFS= read -r value < "${path}" || true
    printf '%s' "${value}"
}

probe_endpoint() {
    # Print the HTTP status the hub returns for this token on one gate path.
    local path="$1" token="$2" status=""
    status="$(curl -sS --max-time "${PROBE_TIMEOUT_SEC}" -o /dev/null -w '%{http_code}' \
        -H "Authorization: Bearer ${token}" "${API_URL%/}${path}" 2>/dev/null)" || status="000"
    printf '%s' "${status}"
}

verify_token() {
    # 0 when both gate endpoints answer 200; otherwise record the failures.
    local token="$1" path status
    FAILURES=""
    for path in "${GATE_PATHS[@]}"; do
        status="$(probe_endpoint "${path}" "${token}")"
        [[ "${status}" == "200" ]] || FAILURES+="${path}=${status} "
    done
    [[ -z "${FAILURES}" ]]
}

report_failures() {
    local why="$1"
    say "${why}: ${FAILURES}"
    say "the CI Standard consistency gate reads this bearer from FLEET_API_TOKEN or ${TOKEN_FILE}"
    say "mint or repair a token with scope for /api/coordination/briefing and /api/v1/memory/context-pack"
}

# ── --check: verify the installed file, write nothing ────────────────────────
if [[ "${MODE}" == "check" ]]; then
    [[ -e "${TOKEN_FILE}" ]] || { say "no token file at ${TOKEN_FILE}"; exit 3; }
    installed="$(read_token_file "${TOKEN_FILE}")" || installed=""
    [[ -n "${installed}" ]] || { say "token file at ${TOKEN_FILE} is empty"; exit 3; }
    if [[ "${VERIFY}" == "1" ]] && ! verify_token "${installed}"; then
        report_failures "token at ${TOKEN_FILE} is refused by the hub"
        exit 1
    fi
    say "token at ${TOKEN_FILE} authenticates against both gate endpoints"
    exit 0
fi

# ── an installed token that already works is left exactly as it is ──────────
if [[ "${VERIFY}" == "1" && -s "${TOKEN_FILE}" ]]; then
    installed="$(read_token_file "${TOKEN_FILE}")" || installed=""
    if [[ -n "${installed}" ]] && verify_token "${installed}"; then
        say "already provisioned: ${TOKEN_FILE} authenticates against both gate endpoints"
        exit 0
    fi
fi

# ── resolve the source token ─────────────────────────────────────────────────
resolved=""
source_label=""
if [[ -n "${FROM_FILE}" ]]; then
    resolved="$(read_token_file "${FROM_FILE}")" || resolved=""
    [[ -n "${resolved}" ]] || die "--from-file ${FROM_FILE} is missing, unreadable or empty"
    source_label="${FROM_FILE}"
elif [[ -n "${FLEET_API_TOKEN:-}" ]]; then
    resolved="${FLEET_API_TOKEN}"
    source_label="FLEET_API_TOKEN"
elif [[ -n "${PRINCIPAL}" ]]; then
    candidate="${IDENTITY_DIR}/agent-tokens/${PRINCIPAL}.token"
    resolved="$(read_token_file "${candidate}")" || resolved=""
    [[ -n "${resolved}" ]] || { say "no agent token for ${PRINCIPAL} at ${candidate}"; exit 3; }
    source_label="${candidate}"
else
    say "no source token: pass --from-file, --principal, or export FLEET_API_TOKEN"
    exit 3
fi

if [[ "${MODE}" == "dry-run" ]]; then
    say "[dry-run] would write ${TOKEN_FILE} (mode 600) from ${source_label}"
    [[ "${VERIFY}" == "1" ]] && say "[dry-run] after probing ${API_URL%/} for ${GATE_PATHS[*]}"
    exit 0
fi

# ── verify before writing, so a rejected token never reaches the file ───────
if [[ "${VERIFY}" == "1" ]] && ! verify_token "${resolved}"; then
    report_failures "token from ${source_label} is refused by the hub"
    exit 1
fi

# ── write atomically: temp file in place, chmod 600, then rename ─────────────
install -d -m 700 "${IDENTITY_DIR}"
tmp_token="$(mktemp "${IDENTITY_DIR}/.token.XXXXXX")"
printf '%s\n' "${resolved}" > "${tmp_token}"
chmod 600 "${tmp_token}"
mv -f "${tmp_token}" "${TOKEN_FILE}"
unset resolved

say "wrote ${TOKEN_FILE} (mode 600) from ${source_label}"
if [[ "${VERIFY}" == "1" ]]; then
    say "verified against both gate endpoints"
else
    say "WARN: --no-verify set; the token was not checked against the hub"
fi
