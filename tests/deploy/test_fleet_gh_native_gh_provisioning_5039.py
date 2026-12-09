"""#5039 (WP4): native Linux gh provisioning path for WSL AGY lanes.

The Dec 8 audit panel (``th_338d9f2edaf7``) fence from #5046 fails the AGY
launcher closed unless the WSL session resolves a *native* Linux ``gh`` — the
Windows interop transports (``/mnt/c`` ``gh.exe``, a ``powershell.exe``-wrapped
pipe) are the audited hang vector. That fence names ``deploy/install-fleet-gh.sh``
as the provisioning path, but the installer dies when ``STAFF_REAL_GH`` is
absent and can never actually provision the binary it requires, so the fence
was unactionable on a fresh distro.

This pins the WP4 provisioning contract:

- without the new flag the installer keeps its fail-closed default (existing
  deployments gain no surprise network installs);
- ``--install-real-gh`` provisions the real Linux gh via the official gh CLI
  apt repository, fail-closed on non-Debian distros, a missing curl, an apt run
  that ends without a resolvable gh, or a non-runnable gh — never silently
  half-installed;
- provisioning goes through a root/``sudo`` prefix so it works inside an
  operator-owned WSL distro;
- the AGY launcher's no-gh failure names the exact invocable provisioning
  command so the operator is never left to guess the WP4 gate's remedy.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

INSTALLER = Path(__file__).resolve().parents[2] / "deploy" / "install-fleet-gh.sh"
AGY_LAUNCHER = Path(__file__).resolve().parents[2] / "scripts" / "launchers" / "launch-agy-lane.ps1"

_PROVISION_FN = "provision_real_gh"


@pytest.mark.unit
def test_installer_recognizes_install_real_gh_flag() -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    assert "--install-real-gh) " in text, "the arg loop must recognize --install-real-gh"
    assert "INSTALL_REAL_GH=1" in text, "the flag must flip the provisioning switch"


@pytest.mark.unit
def test_installer_default_still_fails_closed_when_gh_missing() -> None:
    """Without the flag a missing real gh still dies, and the death names the remedy."""
    text = INSTALLER.read_text(encoding="utf-8")
    die_line = next(line for line in text.splitlines() if 'die "real gh not found' in line)
    assert "--install-real-gh" in die_line, "the fail-closed death must tell the operator how to provision native gh"


@pytest.mark.unit
def test_provision_real_gh_registers_official_gh_cli_apt_repo() -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    body = text[text.index(_PROVISION_FN) :]
    for needle in (
        "https://cli.github.com/packages/githubcli-archive-keyring.gpg",
        "/usr/share/keyrings/githubcli-archive-keyring.gpg",
        "github-cli.list",
        "apt-get update",
        "apt-get install -y gh",
    ):
        assert needle in body, f"provision_real_gh must {needle!r}"
    keyring = body.index("githubcli-archive-keyring.gpg")
    sources = body.index("github-cli.list")
    update = body.index("apt-get update")
    install = body.index("apt-get install -y gh")
    assert keyring < sources < update < install, (
        "provisioning order must be keyring, sources list, apt-get update, apt-get install"
    )


@pytest.mark.unit
def test_provision_real_gh_is_fail_closed_early() -> None:
    """Non-Debian distros and a missing curl must die with a named reason, never half-install."""
    text = INSTALLER.read_text(encoding="utf-8")
    body = text[text.index(_PROVISION_FN) :]
    assert "apt-get not found" in body, "non-Debian distros must die with a named reason"
    assert "curl not found" in body, "a missing curl must die instead of skipping the keyring fetch"


@pytest.mark.unit
def test_provision_real_gh_verifies_gh_runs_after_install() -> None:
    """Post-install the real gh must resolve AND execute, else die (never a dead wrapper)."""
    text = INSTALLER.read_text(encoding="utf-8")
    body = text[text.index(_PROVISION_FN) :]
    assert "command -v" in body and '"${REAL_GH}" --version' in body, (
        "provision must re-verify the gh binary resolves and runs after install"
    )


@pytest.mark.unit
def test_provision_real_gh_uses_sudo_prefix_when_not_root() -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    body = text[text.index(_PROVISION_FN) :]
    assert "id -u" in body, "provisioning must detect the effective uid"
    assert "sudo" in body, "non-root invocations (operator WSL distro) must go through sudo"


@pytest.mark.unit
def test_installer_header_documents_install_real_gh() -> None:
    text = INSTALLER.read_text(encoding="utf-8")
    lines = text.splitlines()
    header_end = next(i for i, line in enumerate(lines) if line.startswith("set "))
    header = "\n".join(lines[:header_end])
    assert "--install-real-gh" in header, "usage header must document the provisioning flag"
    assert f"sed -n '2,{header_end}p'" in text, "the in-script help window must cover the whole header"


@pytest.mark.skipif(os.name != "posix", reason="bash is the native POSIX CI shell")
@pytest.mark.unit
def test_installer_bash_syntax_parses() -> None:
    assert shutil.which("bash") is not None
    done = subprocess.run(["bash", "-n", str(INSTALLER)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stdout + done.stderr


@pytest.mark.unit
def test_agy_launcher_names_the_provisioning_invocation() -> None:
    """The WP4 fence's no-gh death must carry the exact operator-usable remedy command."""
    text = AGY_LAUNCHER.read_text(encoding="utf-8")
    no_gh = [line for line in text.splitlines() if "no_gh_on_wsl_path" in line]
    assert no_gh, "the launcher must keep a named no-gh preflight failure"
    assert any("install-fleet-gh.sh --install-real-gh" in line for line in no_gh), (
        "the no-gh failure must name the provisioning invocation verbatim"
    )
    assert "--install-real-gh" in text[:1500], "the launcher header must document the remedy too"
