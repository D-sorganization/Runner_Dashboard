#!/usr/bin/env bash
# install-fleet-gh.sh — install fail-closed fleet GitHub App gh/git wrappers (RD fleet-gh).
# Usage: deploy/install-fleet-gh.sh [--dry-run] [--install-real-gh]
#
# --install-real-gh additionally provisions the real Linux gh binary from the
# official gh CLI apt repository when STAFF_REAL_GH is missing (WP4 #5039: WSL
# AGY lanes carry gh only over native Linux gh, an interop gh.exe or
# powershell-wrapped pipe hangs inside WSL, so the AGY launcher fails closed
# until this provisioning path has been run inside the distro). Without the
# flag a missing real gh still dies; existing deployments gain no network
# installs by default.
set -Eeuo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="${SCRIPT_DIR}/fleet-gh"
LIB_DIR="${FLEET_GH_LIB:-/usr/local/lib/fleet-gh}"
BIN_DIR="${FLEET_GH_BIN:-/usr/local/bin}"
DROPIN_DIR="/etc/systemd/system/runner-dashboard.service.d"
DROPIN_FILE="${DROPIN_DIR}/fleet-gh.conf"
PROFILE_SNIPPET="/etc/profile.d/fleet-gh.sh"
REAL_GH="${STAFF_REAL_GH:-/usr/bin/gh}"
DEPLOY_DIR="${RUNNER_DASHBOARD_DEPLOY_DIR:-${HOME}/actions-runners/dashboard}"
DRY_RUN=0
INSTALL_REAL_GH=0

die() { echo "install-fleet-gh: $*" >&2; exit 2; }
say() { echo "install-fleet-gh: $*"; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --dry-run) DRY_RUN=1; shift ;;
        --install-real-gh) INSTALL_REAL_GH=1; shift ;;
        -h|--help)
            sed -n '2,11p' "${BASH_SOURCE[0]}"
            exit 0
            ;;
        *) die "unknown argument: $1" ;;
    esac
done

run() {
    if [[ "${DRY_RUN}" == "1" ]]; then
        say "[dry-run] $*"
    else
        eval "$@"
    fi
}

provision_real_gh() {
    # Opt-in WP4 provisioning (--install-real-gh): register the official gh CLI
    # apt repository and install the real gh that the fleet wrapper fronts.
    # Fail closed on anything it cannot guarantee; never leave a half-installed
    # gh the WSL AGY lane transport would trust.
    command -v apt-get >/dev/null 2>&1 || die "provision_real_gh: apt-get not found (not a Debian/Ubuntu distro); install a real gh at ${REAL_GH} manually"
    command -v curl >/dev/null 2>&1 || die "provision_real_gh: curl not found, required to fetch the gh CLI signing keyring"
    local SUDO=""
    if [[ "$(id -u)" != "0" ]]; then SUDO="sudo"; fi
    local KEYRING="/usr/share/keyrings/githubcli-archive-keyring.gpg"
    local ARCH
    ARCH="$(dpkg --print-architecture)"
    run "${SUDO} install -d -m 755 /usr/share/keyrings"
    run "${SUDO} curl -fsSL https://cli.github.com/packages/githubcli-archive-keyring.gpg -o '${KEYRING}'"
    run "echo 'deb [arch=${ARCH} signed-by=${KEYRING}] https://cli.github.com/packages stable main' | ${SUDO} tee /etc/apt/sources.list.d/github-cli.list >/dev/null"
    run "${SUDO} apt-get update"
    run "${SUDO} apt-get install -y gh"
    if [[ "${DRY_RUN}" != "1" ]]; then
        command -v "${REAL_GH}" >/dev/null 2>&1 || die "provision_real_gh: apt finished but gh is still not resolvable at ${REAL_GH}"
        "${REAL_GH}" --version >/dev/null 2>&1 || die "provision_real_gh: ${REAL_GH} is not runnable"
    fi
}

[[ -f "${SOURCE_DIR}/gh_app_credential.py" ]] || die "missing source ${SOURCE_DIR}/gh_app_credential.py"
if command -v "${REAL_GH}" >/dev/null 2>&1; then
    say "real gh found at ${REAL_GH}"
elif [[ "${INSTALL_REAL_GH}" == "1" ]]; then
    provision_real_gh
else
    die "real gh not found at ${REAL_GH} (re-run with --install-real-gh to provision native Linux gh, the only gh transport the WSL AGY lane gate accepts)"
fi

install -d -m 755 "${LIB_DIR}"
install -m 755 "${SOURCE_DIR}/gh_app_credential.py" "${LIB_DIR}/"
install -m 755 "${SOURCE_DIR}/gh" "${LIB_DIR}/gh"
install -m 755 "${SOURCE_DIR}/git-credential-fleet-gh" "${LIB_DIR}/"

run "install -m 755 '${SOURCE_DIR}/gh' '${BIN_DIR}/gh'"
run "install -m 755 '${SOURCE_DIR}/gh-personal' '${BIN_DIR}/gh-personal'"
run "install -m 755 '${SOURCE_DIR}/git-credential-fleet-gh' '${BIN_DIR}/git-credential-fleet-gh'"

if [[ "${DRY_RUN}" == "1" ]]; then
    say "[dry-run] write ${DROPIN_FILE} and ${PROFILE_SNIPPET}"
else
    install -d -m 755 "${DROPIN_DIR}"
    cat >"${DROPIN_FILE}" <<EOF
[Service]
Environment=STAFF_REAL_GH=${REAL_GH}
Environment=FLEET_GH_BACKEND_ROOT=${DEPLOY_DIR}/backend
Environment=FLEET_GH_LIB=${LIB_DIR}
Environment=PATH=${BIN_DIR}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
EOF
    cat >"${PROFILE_SNIPPET}" <<EOF
# fleet-gh: App-token gh wrapper ahead of system gh
export STAFF_REAL_GH="${REAL_GH}"
export FLEET_GH_BACKEND_ROOT="${DEPLOY_DIR}/backend"
export FLEET_GH_LIB="${LIB_DIR}"
export PATH="${BIN_DIR}:\${PATH}"
EOF
    chmod 644 "${PROFILE_SNIPPET}"
fi

if [[ "${DRY_RUN}" != "1" ]]; then
    # A failed App helper must not fall through to an existing personal helper.
    git config --global --unset-all credential.https://github.com.helper || true
    git config --global credential.https://github.com.helper "${BIN_DIR}/git-credential-fleet-gh" || true
fi

say "installed fleet-gh (STAFF_REAL_GH=${REAL_GH}, lib=${LIB_DIR})"
say "reload systemd and open a new shell; run: gh auth status (should show the fleet App bot)"
