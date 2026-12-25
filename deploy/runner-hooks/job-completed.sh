#!/usr/bin/env bash
# Runner job-completed hook (ACTIONS_RUNNER_HOOK_JOB_COMPLETED).
#
# Removes the sentinel lockfile written by job-started.sh. See
# job-started.sh for full context (issue #651).
#
# Notes on robustness:
# - Hook is called by the Worker on success, failure, AND cancellation,
#   so the lockfile is cleared in all normal terminations.
# - If the Worker is killed mid-job (autoscaler race, OOM, etc.) the
#   lockfile stays behind. The cleanup pass (runner-cleanup.sh) garbage-
#   collects stale lockfiles older than $RUNNER_BUSY_LOCK_MAX_AGE_SECONDS
#   (default 86400 = 24h) so they don't permanently mark a runner as
#   busy. A pre-stop sweep in heal-host.sh also clears them.

set -u

LOCK_DIR="${RUNNER_BUSY_LOCK_DIR:-/var/run/runner-busy}"
RUNNER_NAME="${RUNNER_NAME:-${HOSTNAME}-unknown}"

LOCK_FILE="${LOCK_DIR}/${RUNNER_NAME}.lock"
rm -f "$LOCK_FILE" 2>/dev/null || true

# -- Runner temp cleanup (2026-10-17, supersedes runner-post-job.sh) ---------
# DeskComputer runners carried a legacy ACTIONS_RUNNER_HOOK_JOB_COMPLETED in
# <runner>/.env pointing at ~/actions-runners/fleet/runner-post-job.sh.  The
# runner .env wins over the systemd unit's Environment=, so the canonical hook
# never ran there; the legacy script's only job was clearing _work/_temp/*.
# That duty lives here now so runner-hooks-restore.sh can drop the override.
#
# Clears the CONTENTS of <runner>/_work/_temp, never the dir itself, and keeps
# _runner_file_commands: the runner still processes this hook step's own file
# commands after the hook exits.  Best-effort, --one-file-system, bounded.
#
# AGE FILTERED (2026-12-25): this used to delete every entry in _temp no matter
# how new.  On one runner host the next job starts two to five seconds after the
# previous one finishes, so the wipe landed INSIDE the new job: its
# _temp/tmp/pytest-of-<user> base vanished mid-run (pytest then reports
# FileNotFoundError on it for every later test) and _tool_cache was removed
# under virtualenvs kept in the workspace, whose interpreter symlinks point
# into it (that is the "ci-venv/bin/python3: No such file or directory" seen on
# Gasification_Model runs 51783174644 and 51783177136).  Two changes:
#   1. only entries older than RUNNER_HOOK_TEMP_STALE_MINUTES (default 15) are
#      removed, so a job that has just started keeps its temp;
#   2. the tool cache and the runner's extracted actions are never removed
#      here.  They are shared caches, not per-job litter; the daily
#      runner-cleanup.sh pass retires them by age (TOOL_CACHE_DAYS).
_runner_temp="${RUNNER_TEMP:-}"
if [ -z "$_runner_temp" ] && [ -n "${GITHUB_WORKSPACE:-}" ]; then
    case "$GITHUB_WORKSPACE" in
        */_work/*) _runner_temp="${GITHUB_WORKSPACE%%/_work/*}/_work/_temp" ;;
    esac
fi
_temp_stale_min="${RUNNER_HOOK_TEMP_STALE_MINUTES:-15}"
case "$_temp_stale_min" in ''|*[!0-9]*) _temp_stale_min=15 ;; esac
[ "$_temp_stale_min" -ge 1 ] || _temp_stale_min=15
case "$_runner_temp" in
    */_work/_temp)
        if [ -d "$_runner_temp" ] && [ ! -L "$_runner_temp" ]; then
            # Top level: everything except the caches, the file-command channel and `tmp`.
            timeout -k 10s "${RUNNER_HOOK_TEMP_CLEANUP_TIMEOUT_SECONDS:-60}s" find "$_runner_temp" \
                -mindepth 1 -maxdepth 1 \
                ! -name _runner_file_commands ! -name _tool_cache ! -name _actions ! -name tmp \
                -mmin "+${_temp_stale_min}" \
                -exec rm -rf --one-file-system -- {} + 2>/dev/null || true
            # `tmp` is TMPDIR: judge its CONTENTS, never the folder itself.  The folder can be hours
            # old while the newest pytest-N inside it was created seconds ago, and removing the
            # parent would delete the running job's brand-new test dir.
            if [ -d "$_runner_temp/tmp" ] && [ ! -L "$_runner_temp/tmp" ]; then
                timeout -k 10s "${RUNNER_HOOK_TEMP_CLEANUP_TIMEOUT_SECONDS:-60}s" find "$_runner_temp/tmp" \
                    -mindepth 1 -maxdepth 1 \
                    -mmin "+${_temp_stale_min}" \
                    -exec rm -rf --one-file-system -- {} + 2>/dev/null || true
            fi
        fi
        ;;
esac

exit 0
