#!/usr/bin/env bash
# Root-only release-specific scheduler runtime primitives for issue #1138.

verify_root_authority_file() {
    local path="$1"
    [[ -f "${path}" && ! -L "${path}" ]] || fail "root authority is not a regular file"
    [[ "$(stat -c '%U:%G' "${path}")" == "root:root" ]] || fail "file is not root-owned"
    (( (8#$(stat -c '%a' "${path}") & 8#022) == 0 )) || fail "file is group/other writable"
}

verify_root_only_tree() {
    local root="$1"
    [[ -d "${root}" && ! -L "${root}" ]] || fail "root authority tree is absent"
    [[ -z "$(find "${root}" ! -user root -print -quit)" ]] || fail "tree contains a non-root-owned path"
    [[ -z "$(find "${root}" ! -type l -perm /022 -print -quit)" ]] \
        || fail "tree contains a group/other-writable path"
}

# Root-owned selector (#1839); installed by the bootstrap and run by whatever
# /usr/bin/python3 exists, because it only selects and never seeds the runtime.
QUALIFIED_PYTHON_SELECTOR="/usr/local/lib/runner-dashboard/root_python_selector.py"

# Siblings runner-scheduler imports from its own directory (#5128). They are
# installed beside the executable so the release dir resolves them without the
# repository root on PYTHONPATH.
QUALIFIED_SCHEDULER_MODULES=(runner_target_contract.py runner_scheduler_host_pressure.py)

# Preflight (before any mutation): choose the root-owned Python 3.12 that seeds
# the scheduler venv. Fails closed; never falls back to 3.14 or a user runtime.
select_root_scheduler_python() {
    verify_root_authority_file "${QUALIFIED_PYTHON_SELECTOR}"
    local -a explicit=()
    [[ -z "${QUALIFIED_SCHEDULER_PYTHON:-}" ]] || explicit=(--python "${QUALIFIED_SCHEDULER_PYTHON}")
    SCHEDULER_PYTHON="$(/usr/bin/python3 "${QUALIFIED_PYTHON_SELECTOR}" ${explicit[@]+"${explicit[@]}"})" \
        || fail "no root-owned Python 3.12 is available; root-install a vetted Python 3.12 and redeploy"
    [[ "${SCHEDULER_PYTHON}" == /* ]] || fail "scheduler interpreter selection is not an absolute path"
    journal_event "scheduler-python-selected"
}

verify_root_owned_scheduler_runtime() {
    verify_root_only_tree "${QUALIFIED_SCHEDULER_RELEASE}"
    [[ -z "$(find "${QUALIFIED_SCHEDULER_RELEASE}" -type l -print -quit)" ]] \
        || fail "scheduler runtime contains a symlink"
    verify_root_authority_file "${QUALIFIED_SCHEDULER_BIN}"
    local module
    for module in "${QUALIFIED_SCHEDULER_MODULES[@]}"; do
        [[ -f "${QUALIFIED_SCHEDULER_RELEASE}/${module}" ]] \
            || fail "release-specific scheduler module is absent: ${module}"
        verify_root_authority_file "${QUALIFIED_SCHEDULER_RELEASE}/${module}"
    done
    local resolved_python
    resolved_python="$(readlink -f "${QUALIFIED_SCHEDULER_RUNTIME}/bin/python")"
    [[ "${resolved_python}" == "${QUALIFIED_SCHEDULER_RUNTIME}/bin/python" ]] \
        || fail "scheduler interpreter escaped the release runtime"
    verify_root_authority_file "${resolved_python}"
    [[ -x "${resolved_python}" ]] || fail "scheduler interpreter is not executable"
    [[ "$("${QUALIFIED_SCHEDULER_RUNTIME}/bin/python" -c \
        'import sys; print(f"{sys.version_info.major}.{sys.version_info.minor}")')" == "3.12" ]] \
        || fail "root-owned scheduler runtime is not Python 3.12"
}

install_root_owned_scheduler_runtime() {
    local candidate="${TRANSACTION_DIR}/scheduler-release"
    local module
    [[ -n "${SCHEDULER_PYTHON:-}" ]] || fail "scheduler interpreter was not selected during preflight"
    install -d -o root -g root -m 0755 "${QUALIFIED_RELEASE_ROOT}"
    install -d -o root -g root -m 0700 "${candidate}"
    "${SCHEDULER_PYTHON}" -m venv --copies --without-pip "${candidate}/runtime"
    install -o root -g root -m 0555 "${STAGE_DIR}/deploy/runner-scheduler.py" \
        "${candidate}/runner-scheduler.py"
    for module in "${QUALIFIED_SCHEDULER_MODULES[@]}"; do
        install -o root -g root -m 0444 "${STAGE_DIR}/deploy/${module}" "${candidate}/${module}"
    done
    chown -hR root:root "${candidate}"
    find "${candidate}" -type d -exec chmod 0555 {} +
    find "${candidate}" -type f -exec chmod 0444 {} +
    chmod 0555 "${candidate}"/runtime/bin/python*
    chmod 0555 "${candidate}/runner-scheduler.py"
    if [[ -e "${QUALIFIED_SCHEDULER_RELEASE}" ]]; then
        verify_root_owned_scheduler_runtime
        cmp -s "${candidate}/runner-scheduler.py" "${QUALIFIED_SCHEDULER_BIN}" \
            || fail "existing release-specific scheduler differs from the signed artifact"
        for module in "${QUALIFIED_SCHEDULER_MODULES[@]}"; do
            cmp -s "${candidate}/${module}" "${QUALIFIED_SCHEDULER_RELEASE}/${module}" \
                || fail "existing release-specific scheduler differs from the signed artifact"
        done
        # The candidate tree was locked to 0555/0444 above; unlinking its
        # entries needs write permission on the containing directories,
        # which root bypasses but an unprivileged caller does not.
        chmod -R u+w "${candidate}"
        rm -rf -- "${candidate}"
    else
        # rename(2) needs write permission on the moved directory to update its
        # ".." entry; root bypasses this, an unprivileged harness does not.
        chmod u+w "${candidate}"
        mv -- "${candidate}" "${QUALIFIED_SCHEDULER_RELEASE}"
        chmod 0555 "${QUALIFIED_SCHEDULER_RELEASE}"
    fi
    verify_root_owned_scheduler_runtime
}
