#!/usr/bin/env bash
# launch-opencode-lane.sh - POSIX parity of launch-opencode-lane.ps1 (#5082).
# Headless OpenCode CLI lane on a free-promo model; PUBLIC repos only. Exit codes mirror
# lane-exit-codes.ps1. Never self-arms PRs.
set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

EXIT_OK=0
EXIT_LAUNCHER_ERROR=1
EXIT_IDENTITY_PREFLIGHT_FAILED=4
EXIT_CREDENTIAL_MISSING=5
EXIT_CONFIG_INVALID=6
EXIT_PROVIDER_DOWN=7

# Shared provider-down marker gate (#4564): never spawn on a marked-down provider.
LANE_EXIT_PROVIDER_DOWN="$EXIT_PROVIDER_DOWN"
. "$SCRIPT_DIR/lane-provider-state.sh"

LANE="" FOCUS="" MODEL="opencode/big-pickle" VALIDATE=0
TARGET_REPO="D-sorganization/Runner_Dashboard"
PUBLIC_REPO_ALLOWLIST="${PUBLIC_REPO_ALLOWLIST:-D-sorganization/Runner_Dashboard}"
WORK_DIR="${WORK_DIR:-$PWD}"

while [ $# -gt 0 ]; do
  case "$1" in
    --lane) LANE="$2"; shift 2 ;;
    --focus) FOCUS="$2"; shift 2 ;;
    --model) MODEL="$2"; shift 2 ;;
    --target-repo) TARGET_REPO="$2"; shift 2 ;;
    --validate-config) VALIDATE=1; shift ;;
    *) echo "unknown arg: $1" >&2; exit "$EXIT_LAUNCHER_ERROR" ;;
  esac
done

# public_only: TARGET_REPO must be in the comma-separated allowlist (case-insensitive).
want="$(printf '%s' "$TARGET_REPO" | tr '[:upper:]' '[:lower:]')"
allowed=0
IFS=',' read -r -a repos <<< "$PUBLIC_REPO_ALLOWLIST"
for r in "${repos[@]}"; do
  [ "$(printf '%s' "$r" | tr '[:upper:]' '[:lower:]')" = "$want" ] && [ -n "$want" ] && allowed=1
done
if [ "$allowed" -ne 1 ]; then
  echo "PUBLIC_ONLY_VIOLATION repo=$TARGET_REPO model=$MODEL (public_only=true)"
  exit "$EXIT_CONFIG_INVALID"
fi

if [ "$VALIDATE" -eq 1 ]; then
  command -v opencode >/dev/null 2>&1 && [ -d "$WORK_DIR" ] && exit "$EXIT_OK"
  echo "VALIDATE_CONFIG_FAILED"
  exit "$EXIT_CONFIG_INVALID"
fi

[ -n "$LANE" ] && [ -n "$FOCUS" ] || { echo "--lane and --focus required" >&2; exit "$EXIT_LAUNCHER_ERROR"; }

# Provider-down gate (#4564): after config validation, before any session or
# child process exists. A marker prints PROVIDER_DOWN and exits 7.
stop_lane_if_provider_down 'opencode'

# Identity preflight: fleet App must get HTTP 403 from `gh api user`.
# `gh api user` exits non-zero on the expected 403, so capture output with
# `|| true` first; a pipeline under `set -o pipefail` would fail closed here.
id_out="$(gh api user 2>&1 || true)"
case "$id_out" in
  *403*) ;;
  *)
    echo "IDENTITY_PREFLIGHT_FAILED"
    exit "$EXIT_IDENTITY_PREFLIGHT_FAILED"
    ;;
esac

PROMPT="You are an autonomous headless OpenCode CLI worker lane ($LANE, model $MODEL) for D-sorganization.
RULES:
- Always use gh (fleet App wrapper). Never use gh-personal or dieterolson.
- PUBLIC repos only ($TARGET_REPO). Commits end with trailers 'Model: $MODEL' and 'Agent-Id: opencode'.
- One issue -> one non-draft PR targeting main, <500 changed lines. Never self-approve or self-arm (never run gh pr merge --auto on your own PR).
No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT: <ok|blocked|failed> pr=<n> head=<sha> note=<...>.
OPERATOR FOCUS:
$FOCUS"

cd "$WORK_DIR"
exec opencode run --model "$MODEL" --format json "$PROMPT"
