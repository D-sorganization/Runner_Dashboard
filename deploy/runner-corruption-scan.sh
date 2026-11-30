#!/usr/bin/env bash
# runner-corruption-scan.sh
#
# Scan every actions-runner directory under $RUNNER_ROOT for residue from
# mid-job kills (see issue #651) and emit a Prometheus textfile-collector
# snapshot to $PROM_FILE.
#
# Corruption signatures counted per runner:
#
#   * file_commands — files left under
#     <runner>/_work/_temp/_runner_file_commands/.  These are cleaned at the
#     end of every job; anything present while the runner is idle is
#     residue that will cause the next allocation to fail with
#     "Missing file at path: .../_runner_file_commands/save_state_<uuid>".
#
#   * diag_pages   — *.log files under <runner>/_diag/pages/ older than
#     $DIAG_PAGES_MIN_AGE_DAYS.  Two runs colliding on a UUID will abort
#     the runner with "the file '.../<uuid>_<uuid>_1.log' already exists".
#
#   * python_toolcache — incomplete Python tool-cache trees under
#     <runner>/_work/_tool/Python/.  The actions/toolkit writes a sibling
#     marker <version>/<arch>.complete only after a SUCCESSFUL extraction.
#     A <version>/<arch> directory present WITHOUT that marker is a partial
#     extraction — the residue left when a shared cache was raced by a
#     concurrent job, and what makes the next actions/setup-python fail with
#     "Directory not empty", exit-127 "python: command not found", or
#     "ModuleNotFoundError: No module named 'http'".
#
#   * stale_lock — runner-busy lockfiles older than 10 minutes (600s)
#     with no active Runner.Worker process (see issue #1987).
#
#   * python_truncated — Python tool-cache trees that ARE marked complete but
#     whose content is corrupt (issue #4099).  Two file-system signatures:
#     a <version>/<arch>.complete marker whose extracted tree was removed or
#     emptied, and a zero-byte .py module inside a completed tree's
#     site-packages that the owning wheel's RECORD lists with a non-zero size
#     (an interrupted pip write).  pip then reports the dist "already
#     satisfied" and never repairs it, so every job importing that package
#     dies at import time (e.g. "cannot import name 'TerminalFormatter' from
#     'pygments.formatters.terminal'").  Files a wheel genuinely shipped
#     empty (RECORD size 0) and empty __init__.py namespace markers are
#     excluded; a partial write that flushed some bytes but not all is not
#     caught here — it still breaks imports and shows up as job failures.
#
# Output format (gauge):
#
#   # HELP runner_corruption_residue_count Stale corruption-residue file count by kind.
#   # TYPE runner_corruption_residue_count gauge
#   runner_corruption_residue_count{host="HOST",runner="runner-01",kind="file_commands"} 3
#   runner_corruption_residue_count{host="HOST",runner="runner-01",kind="diag_pages"} 1
#   runner_corruption_residue_count{host="HOST",runner="runner-01",kind="python_toolcache"} 0
#   runner_corruption_residue_count{host="HOST",runner="runner-01",kind="stale_lock"} 0
#   runner_corruption_residue_count{host="HOST",runner="runner-01",kind="python_truncated"} 0
#
# Designed to be invoked from a 5-minute systemd timer
# (runner-corruption-scan.timer) and scraped by node_exporter's
# textfile collector. See docs/observability.md.

set -Eeuo pipefail

RUNNER_ROOT="${RUNNER_ROOT:-$HOME/actions-runners}"
RUNNER_BUSY_LOCK_DIR="${RUNNER_BUSY_LOCK_DIR:-/var/run/runner-busy}"
RUNNER_BUSY_LOCK_STALE_SECONDS="${RUNNER_BUSY_LOCK_STALE_SECONDS:-600}"
PROM_FILE="${PROM_FILE:-/var/lib/node_exporter/textfile_collector/runner_corruption.prom}"
DIAG_PAGES_MIN_AGE_DAYS="${DIAG_PAGES_MIN_AGE_DAYS:-1}"
FLEET_NODE_NAME="${FLEET_NODE_NAME:-$(hostname -s 2>/dev/null || hostname)}"

tmp_file="${PROM_FILE}.tmp"
trap 'rm -f -- "$tmp_file"' EXIT

mkdir -p -- "$(dirname -- "$PROM_FILE")"

{
    printf '# HELP runner_corruption_residue_count Stale corruption-residue file count by kind.\n'
    printf '# TYPE runner_corruption_residue_count gauge\n'
} >"$tmp_file"

count_file_commands() {
    local runner_dir="$1"
    local rfc="${runner_dir}/_work/_temp/_runner_file_commands"
    if [[ -d "$rfc" ]]; then
        # Count any regular file under the residue dir (recursive, in case
        # the runner ever nests). We do not filter by age — by contract the
        # directory should be empty between jobs.
        find "$rfc" -type f 2>/dev/null | wc -l | tr -d ' '
    else
        printf '0'
    fi
}

count_diag_pages() {
    local runner_dir="$1"
    local diag="${runner_dir}/_diag/pages"
    if [[ -d "$diag" ]]; then
        find "$diag" -maxdepth 1 -type f -name '*.log' \
            -mtime +"$((DIAG_PAGES_MIN_AGE_DAYS - 1))" 2>/dev/null \
            | wc -l | tr -d ' '
    else
        printf '0'
    fi
}

count_python_toolcache() {
    # Count incomplete Python tool-cache trees under <runner>/_work/_tool.
    # Layout written by the actions/toolkit:
    #   _tool/Python/<version>/<arch>/        (extracted interpreter)
    #   _tool/Python/<version>/<arch>.complete (marker, written last)
    # A <version>/<arch> directory whose sibling .complete marker is missing
    # is a partial/corrupt extraction. We do not filter by age: by contract a
    # cached version is either complete or absent.
    local runner_dir="$1"
    local pyroot="${runner_dir}/_work/_tool/Python"
    [[ -d "$pyroot" ]] || { printf '0'; return; }
    local count=0 archdir
    while IFS= read -r archdir; do
        [[ -n "$archdir" ]] || continue
        if [[ ! -f "${archdir}.complete" ]]; then
            count=$((count + 1))
        fi
    done < <(find "$pyroot" -mindepth 2 -maxdepth 2 -type d 2>/dev/null)
    printf '%s' "$count"
}

count_empty_recorded_modules() {
    # One site-packages tree: count zero-byte .py files (excluding empty
    # __init__.py namespace markers) whose dist RECORD lists size > 0.
    # A wheel that shipped an empty file records size 0, so legitimate
    # empties never match; an interrupted write leaves size 0 on disk.
    local sp="$1" rec rel
    local candidates
    candidates=$( { (cd "$sp" && find . -type f -name '*.py' ! -name '__init__.py' -size 0 2>/dev/null) || true; } \
        | sed 's|^\./||' )
    [[ -n "$candidates" ]] || { printf '0'; return; }
    local count=0
    for rec in "$sp"/*.dist-info/RECORD; do
        [[ -f "$rec" ]] || continue
        while IFS= read -r rel; do
            [[ -n "$rel" ]] || continue
            if awk -F, -v p="$rel" '$1 == p && $3 ~ /^[0-9]+$/ && $3 + 0 > 0 { found = 1; exit } END { exit !found }' "$rec"; then
                count=$((count + 1))
            fi
        done <<< "$candidates"
    done
    printf '%s' "$count"
}

count_python_truncated() {
    # Count content-corrupt Python tool-cache trees that the toolkit marked
    # complete (issue #4099).  The python_toolcache kind above only sees
    # trees WITHOUT the .complete marker; this catches the inverse and worse
    # class: the marker exists, pip/poetry consider the cache usable, yet
    # the interpreter tree is gone or its installed packages were truncated.
    local runner_dir="$1"
    local pyroot="${runner_dir}/_work/_tool/Python"
    [[ -d "$pyroot" ]] || { printf '0'; return; }
    local count=0 marker archdir sp
    while IFS= read -r marker; do
        archdir="${marker%.complete}"
        if [[ ! -d "$archdir" ]] || [[ -z "$(ls -A -- "$archdir" 2>/dev/null)" ]]; then
            count=$((count + 1))
        fi
    done < <(find "$pyroot" -mindepth 2 -maxdepth 2 -type f -name '*.complete' 2>/dev/null)
    while IFS= read -r archdir; do
        [[ -f "${archdir}.complete" ]] || continue
        while IFS= read -r sp; do
            [[ -n "$sp" ]] || continue
            count=$((count + $(count_empty_recorded_modules "$sp")))
        done < <(find "$archdir" -maxdepth 3 -type d -name site-packages 2>/dev/null)
    done < <(find "$pyroot" -mindepth 2 -maxdepth 2 -type d 2>/dev/null)
    printf '%s' "$count"
}

count_stale_locks() {
    # Count stale runner-busy locks for this runner (issue #1987).
    # A lock older than $RUNNER_BUSY_LOCK_STALE_SECONDS (default 10 minutes)
    # with no active Runner.Worker process is stale residue that permanently
    # blocks maintenance and draining.
    local runner_dir="$1"
    local runner_name
    runner_name="$(basename -- "$runner_dir")"
    [[ -d "$RUNNER_BUSY_LOCK_DIR" ]] || { printf '0'; return; }

    local agent_name=""
    if [[ -f "${runner_dir}/.runner" ]]; then
        agent_name=$(grep -o '"agentName"[[:space:]]*:[[:space:]]*"[^"]*"' "${runner_dir}/.runner" 2>/dev/null | cut -d'"' -f4 || true)
    fi

    local count=0 now lock checked_locks=" "
    now=$(date +%s)
    for name in "$runner_name" ${agent_name:+"$agent_name"}; do
        lock="${RUNNER_BUSY_LOCK_DIR}/${name}.lock"
        [[ -f "$lock" ]] || continue
        if [[ "$checked_locks" == *" ${lock} "* ]]; then
            continue
        fi
        checked_locks="${checked_locks}${lock} "

        local mtime age
        mtime=$(stat -c %Y "$lock" 2>/dev/null || echo 0)
        age=$(( now - mtime ))
        if (( age > RUNNER_BUSY_LOCK_STALE_SECONDS )); then
            local worker_running=0
            ps -eo args= 2>/dev/null | grep -F "${runner_dir}/bin" | grep 'Runner\.Worker' >/dev/null 2>&1 && worker_running=1
            if (( worker_running == 0 )); then
                count=$((count + 1))
            fi
        fi
    done
    printf '%s' "$count"
}

if [[ -d "$RUNNER_ROOT" ]]; then
    # shellcheck disable=SC2044  # paths under RUNNER_ROOT are operator-controlled
    while IFS= read -r runner_dir; do
        [[ -n "$runner_dir" ]] || continue
        runner_name="$(basename -- "$runner_dir")"
        fc_count="$(count_file_commands "$runner_dir")"
        dp_count="$(count_diag_pages "$runner_dir")"
        ptc_count="$(count_python_toolcache "$runner_dir")"
        sl_count="$(count_stale_locks "$runner_dir")"
        ptr_count="$(count_python_truncated "$runner_dir")"
        printf 'runner_corruption_residue_count{host="%s",runner="%s",kind="file_commands"} %s\n' \
            "$FLEET_NODE_NAME" "$runner_name" "$fc_count" >>"$tmp_file"
        printf 'runner_corruption_residue_count{host="%s",runner="%s",kind="diag_pages"} %s\n' \
            "$FLEET_NODE_NAME" "$runner_name" "$dp_count" >>"$tmp_file"
        printf 'runner_corruption_residue_count{host="%s",runner="%s",kind="python_toolcache"} %s\n' \
            "$FLEET_NODE_NAME" "$runner_name" "$ptc_count" >>"$tmp_file"
        printf 'runner_corruption_residue_count{host="%s",runner="%s",kind="stale_lock"} %s\n' \
            "$FLEET_NODE_NAME" "$runner_name" "$sl_count" >>"$tmp_file"
        printf 'runner_corruption_residue_count{host="%s",runner="%s",kind="python_truncated"} %s\n' \
            "$FLEET_NODE_NAME" "$runner_name" "$ptr_count" >>"$tmp_file"
    done < <(find "$RUNNER_ROOT" -mindepth 1 -maxdepth 1 -type d -name 'runner-*' 2>/dev/null | sort)
fi

# Atomic publish so node_exporter never sees a half-written file.
mv -f -- "$tmp_file" "$PROM_FILE"
trap - EXIT
