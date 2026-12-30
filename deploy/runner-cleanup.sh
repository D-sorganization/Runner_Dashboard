#!/usr/bin/env bash
set -Eeuo pipefail

# Brick is an explicit fleet hold; exit before creating logs, locks, or metrics.
node_name="$(hostname -s 2>/dev/null || hostname)"
if [[ "${node_name,,}" == "brick" ]]; then
    printf '%s\n' "runner cleanup is disabled on Brick" >&2
    exit 2
fi

RUNNER_ROOT="${RUNNER_ROOT:-$HOME/actions-runners}"
# RUNNER_ROOTS lets a single host serve runners from multiple parent
# directories (e.g. one set under HDD storage, another set under NVMe).
# Format: colon-separated absolute paths, each containing runner-<N>
# subdirs. If unset, falls back to RUNNER_ROOT for backwards compat.
# The cleanup pass accepts a runner workdir if it sits under ANY of
# these roots. Guards against: 2026-05-28 disk fill where
# /home/dieterolson/actions-runners-nvme/runner-*/_work grew unbounded
# because the daily cleanup only knew about
# /home/dieterolson/actions-runners/runner-* and silently skipped
# every nvme unit with "unexpected WorkingDirectory".
RUNNER_ROOTS="${RUNNER_ROOTS:-$RUNNER_ROOT}"
RUNNER_USER="${RUNNER_USER:-${SUDO_USER:-$USER}}"
LOG_DIR="${LOG_DIR:-/var/log/runner-cleanup}"
RUNNER_WORK_DAYS="${RUNNER_WORK_DAYS:-3}"
RUNNER_TEMP_DAYS="${RUNNER_TEMP_DAYS:-1}"
TOOL_CACHE_DAYS="${TOOL_CACHE_DAYS:-21}"
DOCKER_PRUNE_UNTIL="${DOCKER_PRUNE_UNTIL:-168h}"
# Dangling (untagged) images get a much shorter window than build cache.
# Every rebuild of a tagged image (UpstreamDrift rebuilds five
# upstream-drift:<profile> images several times a day) leaves the previous
# image dangling, and nothing else ever removes it: on 2026-09-14
# ControlTower carried 42 dangling images (~100 GiB, none older than 41 h)
# under the 168h window, which is what drove the runner vhdx from 432 to
# 465 GB in nine days. A dangling image is by definition superseded, so a
# few hours is plenty of grace for an in-flight `docker load`/retag.
DOCKER_DANGLING_UNTIL="${DOCKER_DANGLING_UNTIL:-6h}"
# rustup leaks one ~/.rustup/tmp/<id>_dir per interrupted toolchain
# operation (jobs killed mid-`rustup update` by cancel/timeout); 19,627 of
# them (37 GiB) had accumulated on ControlTower in 17 days. Only reaped
# while no rustup process is running so a live install is never touched.
RUSTUP_TMP_HOURS="${RUSTUP_TMP_HOURS:-6}"
JOURNAL_MAX_SIZE="${JOURNAL_MAX_SIZE:-1G}"
DISK_PRESSURE_PERCENT="${DISK_PRESSURE_PERCENT:-85}"
AGGRESSIVE_ON_PRESSURE="${AGGRESSIVE_ON_PRESSURE:-1}"
PRUNE_DOCKER_VOLUMES="${PRUNE_DOCKER_VOLUMES:-0}"
# Orphaned buildx builder state volumes are always reaped, independent of
# PRUNE_DOCKER_VOLUMES. docker/setup-buildx-action creates a fresh
# docker-container builder per job and never removes its
# buildx_buildkit_<builder>_state volume; on 2026-09-14 DeskComputer carried
# 37 of them (119 GiB, 78 stale builder definitions) that no container
# referenced. Only volumes matching that name AND unreferenced by any
# container (dangling) are removed, so user volumes and live builders are
# never touched.
PRUNE_ORPHAN_BUILDX_STATE="${PRUNE_ORPHAN_BUILDX_STATE:-1}"
# Persistent shared buildx builders (#1988, UpstreamDrift #13208): one
# long-lived docker-container builder per host whose state volume IS the layer
# cache, bounded by BuildKit's own GC policy. Cleanup never removes such a
# builder's container (buildx_buildkit_<name>0), its state volume
# (buildx_buildkit_<name>0_state), its cache, or its definition. Space-separated
# names, validated before any docker prune; set to "" to protect none.
PERSISTENT_BUILDX_BUILDERS="${PERSISTENT_BUILDX_BUILDERS-ud-buildkit}"
# Idle leaked ephemeral builders (#2002). A setup-buildx-action builder
# (builder-<uuid>) or a gm-ci-* builder whose post-job `buildx rm` never ran
# keeps its buildx_buildkit_<name>0 container; once that container restarts it
# references its state volume again, so cleanup_orphan_buildx_state (dangling
# volumes only) never reclaims it. reap_idle_builders removes the container,
# state volume and definition of a builder whose name matches one of these
# prefix globs, that was CREATED more than IDLE_BUILDER_MAX_AGE_HOURS ago (a
# restart resets StartedAt, not Created) and whose `docker top` shows no build
# process. PERSISTENT_BUILDX_BUILDERS always win. REAP_IDLE_BUILDERS=0 disables.
REAP_IDLE_BUILDERS="${REAP_IDLE_BUILDERS:-1}"
IDLE_BUILDER_PATTERNS="${IDLE_BUILDER_PATTERNS-builder-* gm-ci-*}"
IDLE_BUILDER_MAX_AGE_HOURS="${IDLE_BUILDER_MAX_AGE_HOURS:-3}"
# Set to 1 automatically when disk pressure is detected (see main()). When on,
# cleanup_docker() ignores age windows and reclaims ALL build cache (incl.
# buildx builders), unused images, and dangling volumes. Docker is the dominant
# space consumer on these hosts (build cache + volumes), and the routine
# age-windowed prune alone let the disk fill to 100% between daily runs
# (2026-05-29 nvme outage). Pruning never stops/removes running containers or
# in-use volumes, so live jobs are unaffected.
DOCKER_AGGRESSIVE="${DOCKER_AGGRESSIVE:-0}"
# Disk-guard mode: a lightweight, runner-safe pass that reclaims docker +
# journal + fstrim ONLY. It never stops runner units, so it is safe to run
# frequently (hourly timer) to catch docker bloat long before the daily full
# cleanup. The full cleanup still bounces idle runners to clear _work.
DISK_GUARD="${DISK_GUARD:-0}"
# /tmp GC (Repository_Management#1489 / #1495): cancelled or crashed CI jobs
# orphan pip build dirs (pip-install-*, pip-build-env-*, ...) directly in
# /tmp. On hosts where /tmp is a RAM-backed tmpfs this exhausts /tmp long
# before any root-disk gate fires, and every subsequent pip install on the
# host dies with ENOSPC — the dependency-install step fails, all real
# quality steps are skipped, and required checks hard-block PRs fleet-wide.
# GC known CI litter patterns by age; drop the age window under tmp
# pressure. Patterns are exact-name-anchored so live job files outside the
# litter set are never touched, and the default age comfortably exceeds any
# healthy install's lifetime.
TMP_DIR="${TMP_DIR:-/tmp}"
# Workstation profile (#1925, install-storage-gc.sh --profile workstation):
# on a host with a logged-in user, /tmp/tmp* belongs to running apps, not to
# CI jobs, and stopped containers are user state. These gates let the same
# script serve both kinds of host; runner defaults are unchanged.
CLEANUP_TMP="${CLEANUP_TMP:-1}"
PRUNE_DOCKER_CONTAINERS="${PRUNE_DOCKER_CONTAINERS:-1}"
TMP_LITTER_HOURS="${TMP_LITTER_HOURS:-6}"
TMP_PRESSURE_PERCENT="${TMP_PRESSURE_PERCENT:-75}"
# Per-runner scratch (Repository_Management#1489 durable fix): jobs whose
# runner .env sets TMPDIR=<runner_dir>/_work/_tmp (see
# deploy/configure-runner-tmpdir.sh) write pip/pytest/tempfile scratch onto
# the data disk instead of the RAM-backed /tmp. Those dirs get the same
# litter GC as /tmp, but only while the owning runner is idle, so a live
# job's scratch is never touched. Name is fixed so cleanup and configure
# agree without sharing state.
RUNNER_TMP_SUBDIR="${RUNNER_TMP_SUBDIR:-_work/_tmp}"
# Global gitconfig hygiene (#1216 follow-up, 2026-10-17): CI jobs that run
# `git config --global url."https://x-access-token:<token>@github.com/".insteadOf`
# leave one expired-token rewrite per run in the runner user's ~/.gitconfig.
# clean-gitconfig-token-rewrites was only run once, at install time, so the
# sections came straight back. Run it from scheduled maintenance -- never from
# the per-job hook, because every runner on the host shares one ~/.gitconfig
# and a live job may depend on the rewrite it just wrote. Runs only when the
# host has runner units and none of them is busy. The cleaner never prints
# token values (userinfo is redacted to ***).
CLEAN_GITCONFIG_TOKEN_REWRITES="${CLEAN_GITCONFIG_TOKEN_REWRITES:-1}"
GITCONFIG_CLEANER="${GITCONFIG_CLEANER:-/usr/local/bin/clean-gitconfig-token-rewrites}"
DRY_RUN="${DRY_RUN:-0}"
COMPACT_VHD="${COMPACT_VHD:-0}"
COMPACT_VHD_ONLY="${COMPACT_VHD_ONLY:-0}"
COMPACT_VHD_DISTRO="${COMPACT_VHD_DISTRO:-Ubuntu-22.04}"
LOCK_FILE="/run/runner-cleanup.lock"
TEXTFILE_COLLECTOR_DIR="${TEXTFILE_COLLECTOR_DIR:-/var/lib/node_exporter/textfile_collector}"
CLEANUP_METRICS_FILE="${CLEANUP_METRICS_FILE:-${TEXTFILE_COLLECTOR_DIR}/runner_cleanup.prom}"

# Tracked by write_metrics(): incremented every time cleanup_runners() fails
# to stop a runner unit. Surfaced as runner_cleanup_stop_failures_total.
CLEANUP_STOP_FAILURES=0
# Tracked by write_metrics(): "ok" for a clean run, "skipped" when another
# instance held the lock, "failed" when main() returns non-zero or the EXIT
# trap fires before main completes.
CLEANUP_RESULT="failed"

# Parse flags. Keep env-var style as the primary interface; flags are a
# convenience wrapper so callers can say `runner-cleanup.sh --compact-vhd`.
while [[ $# -gt 0 ]]; do
    case "$1" in
        --compact-vhd)       COMPACT_VHD=1; shift ;;
        --compact-vhd-only)  COMPACT_VHD_ONLY=1; COMPACT_VHD=1; shift ;;
        --compact-vhd-distro)
            COMPACT_VHD_DISTRO="${2:?--compact-vhd-distro requires a value}"
            shift 2 ;;
        --disk-guard)        DISK_GUARD=1; shift ;;
        --dry-run)           DRY_RUN=1; shift ;;
        -h|--help)
            cat <<'EOF'
Usage: runner-cleanup.sh [--compact-vhd] [--compact-vhd-only]
                         [--compact-vhd-distro NAME] [--disk-guard] [--dry-run]

Environment overrides: RUNNER_ROOT, RUNNER_USER, LOG_DIR, RUNNER_WORK_DAYS,
RUNNER_TEMP_DAYS, TOOL_CACHE_DAYS, DOCKER_PRUNE_UNTIL, DOCKER_DANGLING_UNTIL,
RUSTUP_TMP_HOURS, JOURNAL_MAX_SIZE, CLEANUP_TMP, PRUNE_DOCKER_CONTAINERS,
DISK_PRESSURE_PERCENT, AGGRESSIVE_ON_PRESSURE, PRUNE_DOCKER_VOLUMES,
PRUNE_ORPHAN_BUILDX_STATE,
DOCKER_AGGRESSIVE, DISK_GUARD, COMPACT_VHD, COMPACT_VHD_ONLY,
COMPACT_VHD_DISTRO, DRY_RUN, TMP_DIR, TMP_LITTER_HOURS, TMP_PRESSURE_PERCENT,
RUNNER_TMP_SUBDIR, CLEAN_GITCONFIG_TOKEN_REWRITES, GITCONFIG_CLEANER.

--disk-guard        Lightweight, runner-safe pass: reclaim docker + /tmp and idle-runner
                    TMPDIR CI litter + gitconfig token rewrites (all runners idle)
                    + journal +
                    fstrim ONLY (never stops runner units). Goes aggressive on
                    docker when used% >= DISK_PRESSURE_PERCENT. Safe to run
                    frequently (hourly timer) to keep docker bloat in check
                    between the daily full cleanups.
--compact-vhd       After cleanup, invoke scripts/compact-wsl-vhd.sh to
                    shrink the WSL2 ext4.vhdx back to Windows.
                    Requires UAC elevation on the Windows host.
                    See docs/operations/vhd_compaction.md.
--compact-vhd-only  Skip all in-guest cleanup; just compact the VHDX.
EOF
            exit 0 ;;
        *) echo "Unknown argument: $1" >&2; exit 2 ;;
    esac
done

if [[ "$COMPACT_VHD_ONLY" == "1" ]]; then
    COMPACT_VHD=1
fi

if [[ "$DRY_RUN" != "1" ]]; then
    mkdir -p "$LOG_DIR"
fi

log() {
    printf '%s %s\n' "$(date --iso-8601=seconds)" "$*"
}

run() {
    if [[ "$DRY_RUN" == "1" ]]; then
        log "[dry-run] $*"
        return 0
    fi
    log "+ $*"
    "$@"
}

delete_path() {
    local path="$1"
    log "delete $path"
    [[ "$DRY_RUN" == "1" ]] || rm -rf -- "$path"
}

write_metrics() {
    # A preview must not replace the outcome of the last real cleanup pass.
    [[ "$DRY_RUN" == "1" ]] && return 0
    # Emit a Prometheus textfile-collector snapshot of the last cleanup pass.
    # Invoked from an EXIT trap so partial / failed runs still publish a
    # signal. Failures here are non-fatal: the trap must never mask the
    # underlying exit status of main().
    local host metrics_dir tmp_file
    host="${FLEET_NODE_NAME:-$(hostname -s 2>/dev/null || hostname)}"
    metrics_dir="$(dirname -- "$CLEANUP_METRICS_FILE")"
    if ! mkdir -p -- "$metrics_dir" 2>/dev/null; then
        log "metrics: cannot create $metrics_dir; skipping textfile emit"
        return 0
    fi
    tmp_file="${CLEANUP_METRICS_FILE}.tmp"
    {
        printf '# HELP runner_cleanup_runs_total Total runner cleanup passes by result.\n'
        printf '# TYPE runner_cleanup_runs_total counter\n'
        for result in ok skipped failed; do
            local value=0
            [[ "$result" == "$CLEANUP_RESULT" ]] && value=1
            printf 'runner_cleanup_runs_total{host="%s",result="%s"} %d\n' \
                "$host" "$result" "$value"
        done
        printf '# HELP runner_cleanup_stop_failures_total Runner unit stop failures observed in the last cleanup pass.\n'
        printf '# TYPE runner_cleanup_stop_failures_total counter\n'
        printf 'runner_cleanup_stop_failures_total{host="%s"} %d\n' \
            "$host" "$CLEANUP_STOP_FAILURES"
        printf '# HELP runner_cleanup_last_run_timestamp_seconds Unix timestamp of the last cleanup pass.\n'
        printf '# TYPE runner_cleanup_last_run_timestamp_seconds gauge\n'
        printf 'runner_cleanup_last_run_timestamp_seconds{host="%s"} %d\n' \
            "$host" "$(date +%s)"
    } >"$tmp_file" 2>/dev/null || {
        log "metrics: failed writing $tmp_file"
        rm -f -- "$tmp_file" 2>/dev/null || true
        return 0
    }
    mv -f -- "$tmp_file" "$CLEANUP_METRICS_FILE" 2>/dev/null \
        || log "metrics: failed publishing $CLEANUP_METRICS_FILE"
}

bytes_human() {
    numfmt --to=iec-i --suffix=B --format='%.1f' "$1" 2>/dev/null || printf '%sB' "$1"
}

root_used_percent() {
    local root_pct host_pct host_mnt
    root_pct="$(df -P / | awk 'NR == 2 {gsub("%", "", $5); print $5}')"
    host_mnt="${WSL_HOST_MOUNT:-/mnt/c}"
    if [[ -d "$host_mnt" ]]; then
        host_pct="$(df -P "$host_mnt" 2>/dev/null | awk 'NR == 2 {gsub("%", "", $5); print $5}' || true)"
        if [[ "$host_pct" =~ ^[0-9]+$ ]] && (( host_pct > root_pct )); then
            printf '%s\n' "$host_pct"
            return 0
        fi
    fi
    printf '%s\n' "$root_pct"
}

root_used_bytes() {
    df -PB1 / | awk 'NR == 2 {print $3}'
}

service_workdir() {
    systemctl show "$1" --property=WorkingDirectory --value 2>/dev/null || true
}

unit_active() {
    systemctl is-active --quiet "$1"
}

RUNNER_BUSY_LOCK_DIR="${RUNNER_BUSY_LOCK_DIR:-/var/run/runner-busy}"
RUNNER_BUSY_LOCK_MAX_AGE_SECONDS="${RUNNER_BUSY_LOCK_MAX_AGE_SECONDS:-86400}"
RUNNER_PICKUP_DIR_MAX_AGE_SECONDS="${RUNNER_PICKUP_DIR_MAX_AGE_SECONDS:-30}"
# Safe stop uses runner-scheduler freeze/recheck (#4046); same contract as CT-NVMe recovery.
RUNNER_SCHEDULER="${RUNNER_SCHEDULER:-/usr/local/bin/runner-scheduler}"

runner_busy_via_pickup_dir() {
    # Mirror of backend/runner_autoscaler.py::_runner_busy_via_pickup_dir.
    # The Listener writes _work/_temp/_runner_file_commands/ BEFORE forking
    # the Worker. A recent mtime means the Listener has accepted a job
    # but the Worker hasn't started yet — the exact race window that left
    # corruption residue in issue #651. Stale residue (older than
    # RUNNER_PICKUP_DIR_MAX_AGE_SECONDS) is NOT treated as busy; it gets
    # GC'd by the existing cleanup_runner_workdir paths.
    local runner_dir="$1"
    local fc="${runner_dir}/_work/_temp/_runner_file_commands"
    [[ -d "$fc" ]] || return 1
    local mtime age
    mtime=$(stat -c %Y "$fc" 2>/dev/null || echo 0)
    age=$(( $(date +%s) - mtime ))
    if (( age <= RUNNER_PICKUP_DIR_MAX_AGE_SECONDS )); then
        log "pickup-dir fresh (age=${age}s) — treating $(basename "$runner_dir") as busy"
        return 0
    fi
    return 1
}

runner_name_for_unit() {
    # actions.runner.<org-or-repo>.<runner-name>.service -> <runner-name>
    # Mirrors backend/autoscaler_systemd.py::_runner_name_for_unit. The
    # JOB_STARTED hook keys its lockfile on the *registered* runner name
    # (the unit's last dotted segment), NOT the workdir basename.
    local unit="$1" stem
    stem="${unit%.service}"
    printf '%s' "${stem##*.}"
}

PROC_ROOT="${PROC_ROOT:-/proc}"

lock_worker_pid_stale() {
    # Issue #1987: return 0 (stale) only when the lockfile carries worker_pid=
    # AND that pid is dead or its cmdline no longer contains Runner.Worker
    # (pid reuse). No worker_pid, a malformed one, or no proc filesystem to
    # ask -> return 1 (not provably stale). Mirrors
    # backend/runner_busy_lock.py::lock_is_stale_by_worker_pid.
    local lock="$1" wpid cmdline
    wpid=$(awk -F= '$1=="worker_pid"{print $2; exit}' "$lock" 2>/dev/null || true)
    [[ "$wpid" =~ ^[0-9]+$ ]] || return 1
    [[ -d "$PROC_ROOT" ]] || return 1
    [[ -d "$PROC_ROOT/$wpid" ]] || return 0
    cmdline=$(tr '\0' ' ' 2>/dev/null < "$PROC_ROOT/$wpid/cmdline" || true)
    [[ "$cmdline" == *Runner.Worker* ]] || return 0
    local expected_boot actual_boot expected_start actual_start
    expected_boot=$(awk -F= '$1=="boot_id"{print $2; exit}' "$lock")
    actual_boot=$(cat "$PROC_ROOT/sys/kernel/random/boot_id" 2>/dev/null || true)
    [[ -n "$expected_boot" && -n "$actual_boot" && "$expected_boot" != "$actual_boot" ]] && return 0
    expected_start=$(awk -F= '$1=="worker_starttime"{print $2; exit}' "$lock")
    actual_start=$(sed 's/^.*) //' "$PROC_ROOT/$wpid/stat" 2>/dev/null | awk '{print $20}' || true)
    [[ "$expected_start" =~ ^[0-9]+$ && "$actual_start" =~ ^[0-9]+$ && "$expected_start" != "$actual_start" ]] && return 0
    return 1
}

runner_busy_via_lockfile() {
    # A lock remains protective regardless of age. Only proven worker death or
    # identity mismatch permits removal; age is an investigation signal.
    local runner_name="$1"
    local lock now mtime age
    lock="${RUNNER_BUSY_LOCK_DIR}/${runner_name}.lock"
    [[ -f "$lock" ]] || return 1
    now=$(date +%s)
    mtime=$(stat -c %Y "$lock" 2>/dev/null || echo 0)
    age=$(( now - mtime ))
    if (( age > RUNNER_BUSY_LOCK_MAX_AGE_SECONDS )); then
        log "old runner-busy lockfile (age=${age}s) requires investigation: $lock"
    fi

    # Issue #1987: a lock is stale-by-pid ONLY when the hook recorded the
    # Runner.Worker pid (worker_pid=) and that pid is dead or reused. The
    # legacy pid= is the short-lived hook shell -- dead for the entire job --
    # so locks without worker_pid remain protective.
    if lock_worker_pid_stale "$lock"; then
        log "stale runner-busy lockfile (worker_pid dead or not a Runner.Worker) — removing $lock"
        run rm -f "$lock"
        return 1
    fi

    return 0
}

cleanup_stale_busy_locks() {
    [[ -d "$RUNNER_BUSY_LOCK_DIR" ]] || return 0
    local lock
    for lock in "$RUNNER_BUSY_LOCK_DIR"/*.lock; do
        [[ -f "$lock" ]] || continue
        local runner_name
        runner_name="$(basename "$lock" .lock)"
        runner_busy_via_lockfile "$runner_name" || true
    done
}

runner_busy() {
    local unit="$1" runner_dir="$2"
    local runner_name
    runner_name="$(runner_name_for_unit "$unit")"
    # Layered signals (#651/#640). ANY positive signal counts as busy:
    #  1. Pickup-dir mtime  — recent file-command activity mid-job
    #  2. Lockfile          — Worker has fired JOB_STARTED hook (whole-job span)
    #  3. Process tree      — a live Runner.Worker for this workdir
    if runner_busy_via_pickup_dir "$runner_dir"; then
        return 0
    fi
    if runner_busy_via_lockfile "$runner_name"; then
        return 0
    fi
    ps -eo args= | grep -F "${runner_dir}/bin/Runner.Worker" | grep -v 'grep -F' >/dev/null 2>&1
}

stop_runner_unit_safely() {
    # Issue #4046: freeze/recheck stop — same contract as deploy/runner-scheduler.py.
    local unit="$1"
    if [[ ! -x "$RUNNER_SCHEDULER" ]]; then
        log "skip $unit: ${RUNNER_SCHEDULER} missing; cannot safe-stop (#4046)"
        return 2
    fi
    run "$RUNNER_SCHEDULER" --apply --stop-unit "$unit"
}

list_runner_units() {
    systemctl list-unit-files --type=service --no-legend \
        | awk '$1 ~ /^actions\.runner\..*\.service$/ {print $1}' \
        | sort
}

cleanup_runner_workdir() {
    local runner_dir="$1"
    local work_dir="${runner_dir}/_work"
    [[ -d "$work_dir" ]] || return 0
    log "cleaning runner workdir: $work_dir"
    find "$work_dir" -mindepth 1 -maxdepth 1 -type d \
        ! -name '_actions' \
        ! -name '_PipelineMapping' \
        ! -name '_temp' \
        ! -name '_tool' \
        ! -name '_tmp' \
        ! -name '_pip-cache' \
        ! -name '_uv-cache' \
        ! -name '_conda-pkgs' \
        -mtime +"$RUNNER_WORK_DAYS" \
        -print0 | while IFS= read -r -d '' path; do
            delete_path "$path"
        done
    if [[ -d "$work_dir/_temp" ]]; then
        find "$work_dir/_temp" -mindepth 1 -mtime +"$RUNNER_TEMP_DAYS" \
            -prune -print0 | while IFS= read -r -d '' path; do
                delete_path "$path"
            done
    fi
    if [[ -d "$work_dir/_tool" ]]; then
        find "$work_dir/_tool" -mindepth 2 -maxdepth 2 -type d \
            -mtime +"$TOOL_CACHE_DAYS" \
            -print0 | while IFS= read -r -d '' path; do
                delete_path "$path"
            done
    fi
    # issue #651: clean stale _runner_file_commands left over from
    # jobs that died mid-execution. The directory is normally
    # created+deleted within a single job lifecycle; anything still
    # here when the runner is idle is corruption that causes the
    # next allocation to fail with "Missing file at path:
    # .../_runner_file_commands/save_state_<uuid>".
    if [[ -d "$work_dir/_temp/_runner_file_commands" ]]; then
        delete_path "$work_dir/_temp/_runner_file_commands"
    fi
}

cleanup_runner_diag() {
    # issue #651: rotate the runner's _diag/pages/ output. The actions
    # runner writes UUID-named log files there per page-event; if two
    # runs collide on the same UUID the runner aborts with "The file
    # '.../_diag/pages/<uuid>_<uuid>_1.log' already exists". Capping
    # age + leaving the directory itself in place prevents both the
    # collision and the next allocation's startup failure.
    local runner_dir="$1"
    local diag_dir="${runner_dir}/_diag/pages"
    [[ -d "$diag_dir" ]] || return 0
    find "$diag_dir" -maxdepth 1 -type f -name '*.log' \
        -mtime +"$RUNNER_TEMP_DAYS" \
        -print0 | while IFS= read -r -d '' path; do
            delete_path "$path"
        done
}

cleanup_runners() {
    # Per-runner block: a stop/start failure on ONE runner must not abort the
    # whole pass. Before this guard, `systemctl stop` returning exit 1 (which
    # happens when stop races with a job pickup on that unit and systemctl
    # reports "Job for ... canceled") tripped `set -e` and skipped runners 2..N.
    # Result: on busy hosts the cleanup was a silent no-op every night.
    local unit runner_dir was_active stop_rc start_rc
    while read -r unit; do
        [[ -n "$unit" ]] || continue
        runner_dir="$(service_workdir "$unit")"
        if [[ -z "$runner_dir" || ! -d "$runner_dir" ]]; then
            log "skip $unit: unexpected WorkingDirectory '$runner_dir'"
            continue
        fi
        # Accept the workdir if it sits directly under any configured runner root.
        local _matched=0 _root
        IFS=':' read -r -a _roots_arr <<<"$RUNNER_ROOTS"
        for _root in "${_roots_arr[@]}"; do
            [[ -n "$_root" ]] || continue
            if [[ "$runner_dir" == "$_root"/runner-* ]]; then
                _matched=1
                break
            fi
        done
        if (( _matched == 0 )); then
            log "skip $unit: workdir '$runner_dir' not under any RUNNER_ROOTS entry ($RUNNER_ROOTS)"
            continue
        fi
        if runner_busy "$unit" "$runner_dir"; then
            log "skip $unit: runner is busy"
            continue
        fi
        was_active=0
        stop_rc=0
        if unit_active "$unit"; then
            was_active=1
            stop_runner_unit_safely "$unit" || stop_rc=$?
            if (( stop_rc != 0 )); then
                if (( stop_rc == 2 )); then
                    log "skip $unit: safe stop unavailable; will retry after runner-scheduler is installed"
                    continue
                fi
                # Deferred (busy after freeze) or scheduler stop failed — retry next pass.
                CLEANUP_STOP_FAILURES=$((CLEANUP_STOP_FAILURES + 1))
                log "skip $unit: safe stop deferred or failed (rc=$stop_rc); will retry next pass"
                if ! unit_active "$unit"; then
                    run systemctl start "$unit" || log "warn $unit: restart after failed stop also failed"
                fi
                continue
            fi
        fi
        cleanup_runner_workdir "$runner_dir"
        cleanup_runner_diag "$runner_dir"
        if [[ "$was_active" == "1" ]]; then
            start_rc=0
            run systemctl start "$unit" || start_rc=$?
            if (( start_rc != 0 )); then
                log "error $unit: failed to restart after cleanup (rc=$start_rc); host may have a stuck unit"
            else
                run rm -f "${runner_dir}/.restart-required"
            fi
        fi
    done < <(list_runner_units)
}

cleanup_docker() {
    if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
        log "docker unavailable; skipping docker cleanup"
        return 0
    fi
    validate_persistent_builders || return 2
    validate_idle_builder_patterns || return 2
    local prune_containers="${PRUNE_DOCKER_CONTAINERS:-1}"
    if [[ "$prune_containers" == "1" ]] && ! ensure_persistent_builders_running; then
        prune_containers=0
    fi
    if [[ "$DOCKER_AGGRESSIVE" == "1" ]]; then
        # Disk pressure: reclaim everything reclaimable, ignoring age windows.
        # `prune` only ever removes STOPPED containers, UNUSED images, DANGLING
        # volumes, and idle build cache, so running jobs / in-use volumes /
        # active buildx builders are never touched. Images carrying the `keep`
        # label (docker build --label keep=true) are spared: they are slow,
        # WAN-bound rebuilds that other sessions depend on. Untagged (dangling)
        # copies are always reclaimable even if labelled keep: keep protects
        # tagged images only (#1981).
        if [[ "$prune_containers" == "1" ]]; then run docker container prune --force; fi
        run docker builder prune --all --force
        # buildx builders keep their own cache pools; prune the current one too
        # when the buildx plugin is present (the moby/buildkit builder containers
        # on this host accumulate tens of GB of cache).
        if docker buildx version >/dev/null 2>&1; then
            prune_current_buildx_cache
        fi
        run docker image prune --force --filter dangling=true --filter "until=${DOCKER_DANGLING_UNTIL}"
        run docker image prune --all --force --filter "label!=keep"
        run docker volume prune --force
    else
        if [[ "$prune_containers" == "1" ]]; then run docker container prune --force --filter "until=72h"; fi
        run docker builder prune --all --force --filter "until=${DOCKER_PRUNE_UNTIL}"
        run docker image prune --force --filter dangling=true --filter "until=${DOCKER_DANGLING_UNTIL}"
        if [[ "$PRUNE_DOCKER_VOLUMES" == "1" ]]; then run docker volume prune --force; fi
    fi
    reap_idle_builders
    if [[ "$PRUNE_ORPHAN_BUILDX_STATE" == "1" ]]; then cleanup_orphan_buildx_state; fi
}

IDLE_BUILDER_GLOBS=()

validate_idle_builder_patterns() {
    # Precondition for the idle-builder reaper: each pattern is a lowercase
    # builder-name prefix with an optional trailing '*' (never a bare '*'),
    # and the age threshold is a positive whole number of hours.
    local p
    read -ra IDLE_BUILDER_GLOBS <<< "$IDLE_BUILDER_PATTERNS"
    for p in "${IDLE_BUILDER_GLOBS[@]}"; do
        if [[ ! "$p" =~ ^[a-z0-9][a-z0-9_-]*\*?$ ]]; then
            log "error: invalid IDLE_BUILDER_PATTERNS entry '$p' (must match ^[a-z0-9][a-z0-9_-]*\\*?\$); refusing docker cleanup"
            echo "runner-cleanup: invalid IDLE_BUILDER_PATTERNS entry '$p'" >&2
            return 2
        fi
    done
    if [[ ! "$IDLE_BUILDER_MAX_AGE_HOURS" =~ ^[1-9][0-9]*$ ]]; then
        log "error: invalid IDLE_BUILDER_MAX_AGE_HOURS '$IDLE_BUILDER_MAX_AGE_HOURS' (positive integer hours); refusing docker cleanup"
        echo "runner-cleanup: invalid IDLE_BUILDER_MAX_AGE_HOURS '$IDLE_BUILDER_MAX_AGE_HOURS'" >&2
        return 2
    fi
}

matches_idle_builder_pattern() {
    local p
    for p in "${IDLE_BUILDER_GLOBS[@]}"; do
        # shellcheck disable=SC2053  # $p is a validated glob on purpose
        [[ "$1" == $p ]] && return 0
    done
    return 1
}

builder_has_active_build() {
    # A buildx builder container runs buildkitd (optionally under an init) and
    # nothing else while idle; any other process (buildkit-runc, a RUN step,
    # qemu) is a build in flight. A stopped container (top fails) is idle.
    local procs
    procs="$(docker top "$1" -eo pid,comm 2>/dev/null | awk 'NR > 1 {print $2}')" || return 1
    printf '%s\n' "$procs" | grep -qvxE 'buildkitd|docker-init|tini|' && return 0
    return 1
}

reap_idle_builders() {
    # Callers run validate_persistent_builders and validate_idle_builder_patterns
    # first. Persistent builders (ud-buildkit) are skipped before any other
    # query, so they are never inspected, stopped or removed.
    [[ "$REAP_IDLE_BUILDERS" == "1" ]] || return 0
    local now max_age c b created created_epoch age
    now="$(date +%s)"
    max_age=$(( IDLE_BUILDER_MAX_AGE_HOURS * 3600 ))
    while IFS= read -r c; do
        [[ "$c" =~ ^buildx_buildkit_(.+)0$ ]] || continue
        b="${BASH_REMATCH[1]}"
        is_persistent_builder "$b" && continue
        matches_idle_builder_pattern "$b" || continue
        created="$(docker inspect --format '{{.Created}}' "$c" 2>/dev/null)" || continue
        created_epoch="$(date -d "$created" +%s 2>/dev/null)" || continue
        age=$(( now - created_epoch ))
        (( age > max_age )) || continue
        builder_has_active_build "$c" && { log "keeping buildx builder $b: build in progress"; continue; }
        log "reaping idle buildx builder $b (created $(( age / 3600 ))h ago, no active build)"
        [[ "$DRY_RUN" == "1" ]] && continue
        docker rm -f "$c" >/dev/null 2>&1 || true
        docker volume rm "${c}_state" >/dev/null 2>&1 || true
        if docker buildx version >/dev/null 2>&1; then
            docker buildx rm "$b" >/dev/null 2>&1 || true
        fi
    done < <(docker ps -a --filter name=buildx_buildkit_ --format '{{.Names}}' 2>/dev/null || true)
}

cleanup_orphan_buildx_state() {
    # Reap buildx builder state volumes no container references, then the
    # builder definitions whose containers are gone. `dangling=true` is the
    # engine's own "unreferenced" predicate, so a builder mid-job (its
    # buildkitd container running) keeps its volume.
    # A persistent builder's state volume is the shared layer cache: never
    # reaped, even while its container is momentarily gone.
    local vols count=0
    vols="$(docker volume ls -q --filter dangling=true --filter name=buildx_buildkit_ 2>/dev/null | grep "_state$" \
        | grep -vxF -f <(persistent_state_volumes) || true)"
    [[ -n "$vols" ]] || return 0
    count="$(printf "%s\n" "$vols" | wc -l)"
    log "reaping $count orphaned buildx builder state volumes"
    if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
    printf "%s\n" "$vols" | xargs -r docker volume rm >/dev/null 2>&1 || true
    # Drop only the builder definitions whose state volume was just reaped
    # (volume buildx_buildkit_<builder>0_state <-> builder <builder>); a
    # builder that still owns a volume is left alone even if idle.
    if docker buildx version >/dev/null 2>&1; then
        local v b
        for v in $vols; do
            b="${v#buildx_buildkit_}"; b="${b%0_state}"
            docker buildx rm "$b" >/dev/null 2>&1 || true
        done
    fi
}

PERSISTENT_BUILDERS=()

validate_persistent_builders() {
    # Precondition for every docker prune: each allowlisted name is a plain
    # builder name. read -ra splits without glob expansion.
    local b
    read -ra PERSISTENT_BUILDERS <<< "$PERSISTENT_BUILDX_BUILDERS"
    for b in "${PERSISTENT_BUILDERS[@]}"; do
        if [[ ! "$b" =~ ^[a-z0-9][a-z0-9_-]*$ ]]; then
            log "error: invalid PERSISTENT_BUILDX_BUILDERS entry '$b' (must match ^[a-z0-9][a-z0-9_-]*\$); refusing docker cleanup"
            echo "runner-cleanup: invalid PERSISTENT_BUILDX_BUILDERS entry '$b'" >&2
            return 2
        fi
    done
}

is_persistent_builder() {
    local b
    for b in "${PERSISTENT_BUILDERS[@]}"; do
        [[ "$1" == "$b" ]] && return 0
    done
    return 1
}

persistent_state_volumes() {
    local b
    for b in "${PERSISTENT_BUILDERS[@]}"; do
        printf "buildx_buildkit_%s0_state\n" "$b"
    done
}

ensure_persistent_builders_running() {
    # `container prune` removes STOPPED containers, and a persistent builder's
    # container stops on every host reboot. Start any stopped one first; if that
    # fails, report it so the caller skips container prune for this run.
    local b c state rc=0
    for b in "${PERSISTENT_BUILDERS[@]}"; do
        c="buildx_buildkit_${b}0"
        state="$(docker inspect --format '{{.State.Status}}' "$c" 2>/dev/null || true)"
        case "$state" in
            "" | running) ;;
            *)
                if run docker start "$c" >/dev/null; then
                    log "started stopped persistent buildx builder $c (was $state)"
                else
                    log "warn: cannot start persistent buildx builder $c (state=$state); skipping container prune this run"
                    rc=1
                fi
                ;;
        esac
    done
    return "$rc"
}

prune_current_buildx_cache() {
    # `docker buildx prune` acts on the current builder. A persistent builder's
    # cache is bounded by its own BuildKit GC policy, so it is never pruned here.
    local current
    current="$(docker buildx inspect 2>/dev/null | awk '$1 == "Name:" {print $2; exit}' || true)"
    if [[ -n "$current" ]] && is_persistent_builder "$current"; then
        log "keeping cache of persistent buildx builder '$current' (bounded by BuildKit GC)"
        return 0
    fi
    run docker buildx prune --all --force ${current:+--builder "$current"}
}

tmp_used_percent() {
    df -P "$TMP_DIR" 2>/dev/null | awk 'NR == 2 {gsub("%", "", $5); print $5}'
}

tmp_litter_age_min() {
    # Age window in minutes for litter GC. Tightens to 30m under /tmp
    # pressure so a nearly-full tmpfs is reclaimed now, not six hours later.
    local age_min=$(( TMP_LITTER_HOURS * 60 ))
    local used
    used="$(tmp_used_percent)"
    if [[ -n "$used" && "$used" -ge "$TMP_PRESSURE_PERCENT" ]]; then
        # stderr: callers capture stdout as the age value (2026-10-11 #1925).
        log >&2 "tmp pressure detected (${used}% >= ${TMP_PRESSURE_PERCENT}% on ${TMP_DIR}); lowering litter age window to 30m"
        age_min=30
    fi
    printf '%s' "$age_min"
}

cleanup_litter_in() {
    # GC known CI-litter entries directly under "$1" older than "$2" minutes.
    # Top-level only, exact-name-anchored allowlist: live job files outside
    # the litter set are never touched. rm -rf on a still-referenced dir is
    # safe: a job that somehow still holds an fd keeps its data via the
    # open handle. `tmp*` is Python tempfile's default prefix (mkdtemp /
    # NamedTemporaryFile), the second-largest consumer after pip-* in the
    # 2026-08-29 and 2026-09-01 incidents; `pymp-*` is multiprocessing's.
    #
    # Vanishing-entry race (#9443 follow-up): a CI job routinely deletes its
    # own pip temporaries between find's readdir and its stat/-exec, so find
    # prints
    #     find: '/tmp/pip-unpack-54p8nq45': No such file or directory
    # and exits non-zero. Under `set -Eeuo pipefail` that failed the whole
    # unit and silently skipped every later stage of the daily pass -- the
    # unit sat in `Result: exit-code` for hours while only the hourly
    # disk-guard pass worked. That race is benign (the entry we wanted gone
    # is gone), so it must not fail the pass.
    #
    # It is filtered by exact condition, NOT by blanket `2>/dev/null ||
    # true`: a real fault -- above all "Permission denied", the symptom of
    # the ownership damage this series is about -- must still fail loudly.
    local dir="$1" age_min="$2"
    [[ -d "$dir" ]] || return 0

    if [[ "$DRY_RUN" == "1" ]]; then
        log "[dry-run] litter GC in $dir (age >${age_min}m)"
        return 0
    fi

    local err_file rc=0 unexpected vanished
    err_file="$(mktemp)"
    log "+ litter GC in $dir (age >${age_min}m)"
    find "$dir" -mindepth 1 -maxdepth 1 \
        \( -name 'pip-install-*' -o -name 'pip-ephem-wheel-cache-*' \
           -o -name 'pip-build-env-*' -o -name 'pip-metadata-*' \
           -o -name 'pip-req-build-*' -o -name 'pip-unpack-*' \
           -o -name 'pip-uninstall-*' -o -name 'pip-build-tracker-*' \
           -o -name 'pip-target-*' -o -name 'pytest-of-*' \
           -o -name 'node-compile-cache' -o -name 'npm-*' \
           -o -name 'tmp*' -o -name 'pymp-*' \) \
        -mmin "+${age_min}" -exec rm -rf -- {} + 2>"$err_file" || rc=$?

    unexpected="$(grep -v 'No such file or directory' -- "$err_file" || true)"
    vanished="$(grep -c 'No such file or directory' -- "$err_file" || true)"
    rm -f -- "$err_file"

    if [[ -n "$unexpected" ]]; then
        log "litter GC in $dir failed (find rc=${rc}):"
        printf '%s\n' "$unexpected" >&2
        return "$(( rc == 0 ? 1 : rc ))"
    fi
    if [[ "${vanished:-0}" -gt 0 ]]; then
        log "litter GC in $dir: ${vanished} entr(ies) vanished mid-scan (benign concurrent-job race)"
    fi
    return 0
}

cleanup_tmp() {
    # Only ever removes entries matching the known CI litter patterns,
    # aged past the window (see cleanup_litter_in).
    local age_min used
    if [[ "${CLEANUP_TMP:-1}" != "1" ]]; then
        log "tmp GC disabled (CLEANUP_TMP=${CLEANUP_TMP})"
        return 0
    fi
    used="$(tmp_used_percent)"
    age_min="$(tmp_litter_age_min)"
    cleanup_litter_in "$TMP_DIR" "$age_min"
    log "tmp cleanup done tmp_used=$(tmp_used_percent)% (was ${used:-?}%)"
}

cleanup_runner_tmpdirs() {
    # Same litter GC for each runner's relocated TMPDIR
    # (<runner_dir>/$RUNNER_TMP_SUBDIR), skipping busy runners. Runner-safe:
    # never stops units, so it runs in the hourly disk-guard pass too.
    local unit runner_dir tmp_dir age_min
    age_min="$(tmp_litter_age_min)"
    while read -r unit; do
        [[ -n "$unit" ]] || continue
        runner_dir="$(service_workdir "$unit")"
        tmp_dir="${runner_dir}/${RUNNER_TMP_SUBDIR}"
        [[ -n "$runner_dir" && -d "$tmp_dir" ]] || continue
        if runner_busy "$unit" "$runner_dir"; then
            log "skip runner tmpdir $tmp_dir: runner is busy"
            continue
        fi
        log "cleaning runner tmpdir: $tmp_dir"
        cleanup_litter_in "$tmp_dir" "$age_min"
    done < <(list_runner_units)
}

cleanup_rustup_tmp() {
    local home tmp
    home="$(getent passwd "$RUNNER_USER" 2>/dev/null | cut -d: -f6)"
    tmp="${home:-/nonexistent}/.rustup/tmp"
    [[ -d "$tmp" ]] || return 0
    if pgrep -x rustup >/dev/null 2>&1 || pgrep -f "rustup-init" >/dev/null 2>&1; then
        log "rustup is running; skipping rustup tmp GC"
        return 0
    fi
    local count
    count="$(find "$tmp" -mindepth 1 -maxdepth 1 -mmin "+$(( RUSTUP_TMP_HOURS * 60 ))" 2>/dev/null | wc -l)"
    [[ "$count" -gt 0 ]] || return 0
    log "rustup tmp GC: reaping $count entries older than ${RUSTUP_TMP_HOURS}h in $tmp"
    if [[ "$DRY_RUN" == "1" ]]; then return 0; fi
    find "$tmp" -mindepth 1 -maxdepth 1 -mmin "+$(( RUSTUP_TMP_HOURS * 60 ))" -exec rm -rf {} + 2>/dev/null || true
}

cleanup_gitconfig_token_rewrites() {
    local unit runner_dir units=0
    if [[ "$CLEAN_GITCONFIG_TOKEN_REWRITES" != "1" ]]; then
        log "gitconfig token-rewrite cleanup disabled (CLEAN_GITCONFIG_TOKEN_REWRITES=${CLEAN_GITCONFIG_TOKEN_REWRITES})"
        return 0
    fi
    if [[ ! -x "$GITCONFIG_CLEANER" ]]; then
        log "gitconfig token-rewrite cleanup skipped: $GITCONFIG_CLEANER not installed"
        return 0
    fi
    while read -r unit; do
        [[ -n "$unit" ]] || continue
        units=$((units + 1))
        runner_dir="$(service_workdir "$unit")"
        if runner_busy "$unit" "$runner_dir"; then
            log "gitconfig token-rewrite cleanup skipped: $unit is busy (runners share ~/.gitconfig)"
            return 0
        fi
    done < <(list_runner_units)
    if (( units == 0 )); then
        log "gitconfig token-rewrite cleanup skipped: no runner units on this host"
        return 0
    fi
    run sudo -u "$RUNNER_USER" -H "$GITCONFIG_CLEANER" \
        || log "warn: gitconfig token-rewrite cleanup failed (rc=$?)"
}

cleanup_common_caches() {
    run apt-get autoclean
    command -v pip3 >/dev/null 2>&1 && run sudo -u "$RUNNER_USER" -H pip3 cache purge
    command -v npm >/dev/null 2>&1 && run sudo -u "$RUNNER_USER" -H npm cache verify
    command -v pre-commit >/dev/null 2>&1 && run sudo -u "$RUNNER_USER" -H pre-commit gc
    command -v journalctl >/dev/null 2>&1 && run journalctl --vacuum-size="$JOURNAL_MAX_SIZE"
}

# Compact the WSL2 VHDX after in-guest cleanup. Invokes the shared
# scripts/compact-wsl-vhd.sh helper which in turn triggers an elevated
# powershell.exe Optimize-VHD on the Windows host. Terminates the running
# WSL session by design (wsl --shutdown), so only call when the caller has
# opted in via --compact-vhd / COMPACT_VHD=1.
compact_wsl_vhd() {
    local here repo_root helper
    here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
    repo_root="$(cd -- "$here/../.." && pwd)"
    helper="$repo_root/scripts/compact-wsl-vhd.sh"
    if [[ ! -x "$helper" ]]; then
        log "compact-vhd: helper not found or not executable at $helper; skipping"
        return 0
    fi
    if ! command -v powershell.exe >/dev/null 2>&1; then
        log "compact-vhd: powershell.exe unavailable (not a WSL host?); skipping"
        return 0
    fi
    log "compact-vhd: invoking $helper (distro=${COMPACT_VHD_DISTRO})"
    if [[ "$DRY_RUN" == "1" ]]; then
        run "$helper" --distro "$COMPACT_VHD_DISTRO" --dry-run
    else
        run "$helper" --distro "$COMPACT_VHD_DISTRO"
    fi
}

main() {
    # Read-only previews need no exclusive lock and must not create/truncate it.
    if [[ "$DRY_RUN" != "1" ]]; then
        exec 9>"$LOCK_FILE"
        if ! flock -n 9; then
            log "another cleanup is already running; exiting"
            CLEANUP_RESULT="skipped"
            return 0
        fi
    fi
    local before after used
    before="$(root_used_bytes)"
    used="$(root_used_percent)"
    log "runner cleanup starting root_used=${used}% root_size=$(bytes_human "$before") dry_run=$DRY_RUN"
    if [[ "$AGGRESSIVE_ON_PRESSURE" == "1" && "$used" -ge "$DISK_PRESSURE_PERCENT" ]]; then
        log "disk pressure detected (${used}% >= ${DISK_PRESSURE_PERCENT}%); lowering retention windows"
        RUNNER_WORK_DAYS=0
        RUNNER_TEMP_DAYS=0
        TOOL_CACHE_DAYS=7
        if [[ "$DISK_GUARD" != "1" ]]; then
            DOCKER_AGGRESSIVE=1
        fi
    fi
    cleanup_stale_busy_locks
    if [[ "$DISK_GUARD" == "1" ]]; then
        # Runner-safe fast pass: reclaim docker + journal + trim only. Never
        # touches runner units, so it can run on a frequent timer without
        # bouncing idle runners every pass. Never inherit aggressive Docker
        # pruning in this unattended guard, even under disk pressure.
        DOCKER_AGGRESSIVE=0
        log "disk-guard mode: docker + tmp + gitconfig + journal + fstrim only (no runner bounce)"
        cleanup_docker
        cleanup_tmp
        cleanup_runner_tmpdirs
        cleanup_gitconfig_token_rewrites
        command -v journalctl >/dev/null 2>&1 && run journalctl --vacuum-size="$JOURNAL_MAX_SIZE"
        command -v fstrim >/dev/null 2>&1 && run fstrim -av
    elif [[ "$COMPACT_VHD_ONLY" != "1" ]]; then
        cleanup_runners
        cleanup_docker
        cleanup_tmp
        cleanup_runner_tmpdirs
        cleanup_gitconfig_token_rewrites
        cleanup_rustup_tmp
        cleanup_common_caches
        command -v fstrim >/dev/null 2>&1 && run fstrim -av
    else
        log "compact-vhd-only mode: skipping in-guest cleanup"
    fi
    after="$(root_used_bytes)"
    log "runner cleanup finished root_size=$(bytes_human "$after") reclaimed_estimate=$(bytes_human "$((before - after))")"
    if [[ "$COMPACT_VHD" == "1" ]]; then
        compact_wsl_vhd
    fi
    CLEANUP_RESULT="ok"
}

# Emit a textfile-collector metric on every exit path. The trap fires
# regardless of whether main() returned cleanly, hit set -e, or was
# interrupted, so silent regressions (issue #651) can no longer accumulate
# undetected — Prometheus will see runner_cleanup_runs_total{result="failed"}.
trap 'write_metrics' EXIT

main "$@"
