"""OpenCode CLI headless lane provider (#5082, panel th_e5f831fc8a35).

Covers: dynamic promo-model catalog + shared per-model quota circuit breaker
(half-open probe), public-repo allowlist / no-self-arming / exit-code contract
in the launcher, and OpenCode tracking in fleet-cli-inventory.ps1.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from opencode_catalog import (  # noqa: E402
    BreakerState,
    OpenCodeCatalog,
    QuotaCircuitBreaker,
    is_public_repo_allowed,
)

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "scripts" / "launchers" / "launch-opencode-lane.ps1"
LAUNCHER_SH = ROOT / "scripts" / "launchers" / "launch-opencode-lane.sh"
INVENTORY = ROOT / "scripts" / "fleet-cli-inventory.ps1"


# --- catalog -------------------------------------------------------------
def test_promo_entry_defaults_are_free_promo_public_only() -> None:
    cat = OpenCodeCatalog()
    e = cat.register("opencode/big-pickle", state="canary", ttl_seconds=3600, now=100.0)
    assert e.tier == "free-promo"
    assert e.public_only is True
    assert e.state == "canary"
    assert e.expires_at == 3700.0


def test_invalid_state_and_ttl_rejected() -> None:
    cat = OpenCodeCatalog()
    with pytest.raises(ValueError):
        cat.register("m-1", state="bogus", ttl_seconds=10, now=0.0)
    with pytest.raises(ValueError):
        cat.register("m-1", state="active", ttl_seconds=0, now=0.0)
    with pytest.raises(ValueError):
        cat.register("", state="active", ttl_seconds=10, now=0.0)


def test_dispatchable_excludes_expired_and_quarantined() -> None:
    cat = OpenCodeCatalog()
    cat.register("a-1", state="active", ttl_seconds=100, now=0.0)
    cat.register("b-1", state="canary", ttl_seconds=100, now=0.0)
    cat.register("c-1", state="quarantined", ttl_seconds=100, now=0.0)
    cat.register("d-1", state="active", ttl_seconds=10, now=0.0)
    assert cat.dispatchable(now=50.0) == ["a-1", "b-1"]


def test_open_breaker_removes_model_from_dispatchable() -> None:
    cat = OpenCodeCatalog(failure_threshold=2, cooldown_seconds=60.0)
    cat.register("a-1", state="active", ttl_seconds=1000, now=0.0)
    cat.record_failure("a-1", now=1.0)
    cat.record_failure("a-1", now=2.0)
    assert cat.dispatchable(now=3.0) == []
    # after cooldown the half-open probe makes it visible again
    assert cat.dispatchable(now=70.0) == ["a-1"]


# --- breaker -------------------------------------------------------------
def test_breaker_opens_after_threshold_and_blocks() -> None:
    b = QuotaCircuitBreaker(failure_threshold=3, cooldown_seconds=30.0)
    for t in (1.0, 2.0):
        b.record_failure(now=t)
        assert b.state(now=t) is BreakerState.CLOSED
    b.record_failure(now=3.0)
    assert b.state(now=3.0) is BreakerState.OPEN
    assert b.allow(now=4.0) is False


def test_half_open_allows_exactly_one_probe() -> None:
    b = QuotaCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    b.record_failure(now=0.0)
    assert b.state(now=31.0) is BreakerState.HALF_OPEN
    assert b.allow(now=31.0) is True
    assert b.allow(now=31.5) is False  # probe in flight


def test_half_open_probe_success_closes_failure_reopens() -> None:
    b = QuotaCircuitBreaker(failure_threshold=1, cooldown_seconds=30.0)
    b.record_failure(now=0.0)
    assert b.allow(now=31.0)
    b.record_success(now=32.0)
    assert b.state(now=32.0) is BreakerState.CLOSED
    b.record_failure(now=40.0)
    assert b.allow(now=71.0)
    b.record_failure(now=72.0)
    assert b.state(now=72.0) is BreakerState.OPEN
    assert b.allow(now=80.0) is False


def test_breaker_is_shared_per_model_across_lanes() -> None:
    cat = OpenCodeCatalog(failure_threshold=1, cooldown_seconds=30.0)
    cat.register("a-1", state="active", ttl_seconds=1000, now=0.0)
    assert cat.breaker("a-1") is cat.breaker("a-1")
    cat.record_failure("a-1", now=1.0)  # lane A hits quota
    assert cat.allow("a-1", now=2.0) is False  # lane B sees it too


def test_unknown_model_never_allowed() -> None:
    assert OpenCodeCatalog().allow("nope-1", now=0.0) is False


def test_invalid_breaker_args() -> None:
    with pytest.raises(ValueError):
        QuotaCircuitBreaker(failure_threshold=0, cooldown_seconds=1.0)
    with pytest.raises(ValueError):
        QuotaCircuitBreaker(failure_threshold=1, cooldown_seconds=0.0)


# --- public repo allowlist ------------------------------------------------
def test_public_repo_allowlist() -> None:
    allow = ["D-sorganization/Runner_Dashboard", "D-sorganization/Public_Thing"]
    assert is_public_repo_allowed("D-sorganization/Runner_Dashboard", allow)
    assert is_public_repo_allowed("d-sorganization/runner_dashboard", allow)
    assert not is_public_repo_allowed("D-sorganization/Private_Repo", allow)
    assert not is_public_repo_allowed("", allow)
    assert not is_public_repo_allowed("D-sorganization/Runner_Dashboard", [])


# --- launcher contract -----------------------------------------------------
def test_launcher_exists_and_uses_exit_contract() -> None:
    text = LAUNCHER.read_text(encoding="utf-8")
    assert r'. "$PSScriptRoot\lane-exit-codes.ps1"' in text
    assert "[switch]$ValidateConfig" in text
    assert "$LANE_EXIT_CONFIG_INVALID" in text
    assert "$LANE_EXIT_IDENTITY_PREFLIGHT_FAILED" in text
    assert "No narration between tool calls. Final answer <= 5 lines, last line STAFF_RESULT:" in text
    assert "Model: $Model" in text
    assert "Agent-Id: opencode" in text


def test_launcher_enforces_public_only_allowlist() -> None:
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "[string[]]$PublicRepoAllowlist" in text
    assert "public_only" in text
    assert "$LANE_EXIT_CONFIG_INVALID" in text


def test_launcher_forbids_self_arming() -> None:
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "never run gh pr merge --auto" in text.lower().replace("`", "")
    assert "Never self-approve" in text
    # the launcher itself must never invoke auto-merge
    for line in text.splitlines():
        stripped = line.strip().strip('",')
        assert not stripped.startswith("gh pr merge"), line


def test_launcher_never_writes_secrets_or_uses_personal_gh() -> None:
    text = LAUNCHER.read_text(encoding="utf-8")
    assert "Protect-RdSecrets" in text
    assert "gh-personal" in text  # only in the prohibition
    assert "Never use gh-personal" in text


def test_launcher_sh_parity() -> None:
    text = LAUNCHER_SH.read_text(encoding="utf-8")
    assert text.startswith("#!")
    assert "set -euo pipefail" in text
    for code in ("EXIT_CONFIG_INVALID=6", "EXIT_IDENTITY_PREFLIGHT_FAILED=4", "EXIT_CREDENTIAL_MISSING=5"):
        assert code in text
    assert "--validate-config" in text
    assert "PUBLIC_REPO_ALLOWLIST" in text
    assert "never run gh pr merge --auto" in text
    assert "Never self-approve" in text
    assert "\r" not in text


def _find_bash() -> str:
    candidates = [os.environ.get("RD_TEST_BASH"), shutil.which("bash")]
    candidates += [
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
    ]
    for cand in candidates:
        if cand and Path(cand).name.lower() == "bash.exe":
            # The WSL launcher at C:\Windows\System32\bash.exe mangles Windows
            # paths; prefer a real Git-for-Windows bash when one is present.
            if "system32" in cand.lower() and any(p and Path(p).exists() for p in candidates[2:]):
                continue
            return cand
    pytest.skip("bash not available")
    raise AssertionError("unreachable")


def _run_launcher_sh_with_stub_gh(tmp_path: Path, gh_body: str) -> subprocess.CompletedProcess[str]:
    bash = _find_bash()
    stub_dir = tmp_path / "stubbin"
    stub_dir.mkdir()
    gh_stub = stub_dir / "gh"
    gh_stub.write_text(f"#!/usr/bin/env bash\n{gh_body}\n", encoding="utf-8")
    oc_stub = stub_dir / "opencode"
    oc_stub.write_text("#!/usr/bin/env bash\necho OPENCODE_STUB_RAN\n", encoding="utf-8")
    gh_stub.chmod(0o755)
    oc_stub.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{stub_dir}:{env.get('PATH', '')}"
    env["WORK_DIR"] = str(tmp_path)
    return subprocess.run(
        [bash, LAUNCHER_SH.as_posix(), "--lane", "test-lane", "--focus", "focus"],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(tmp_path),
        timeout=30,
        check=False,
    )


def test_launcher_sh_identity_preflight_passes_on_fleet_403(tmp_path: Path) -> None:
    # Fleet App identity: `gh api user` prints HTTP 403 and exits non-zero.
    # Under `set -euo pipefail` the preflight must not fail closed here.
    result = _run_launcher_sh_with_stub_gh(
        tmp_path, "echo 'gh: Resource not accessible by integration (HTTP 403)' >&2; exit 1"
    )
    assert "IDENTITY_PREFLIGHT_FAILED" not in result.stdout + result.stderr
    assert "OPENCODE_STUB_RAN" in result.stdout
    assert result.returncode == 0


def test_launcher_sh_identity_preflight_fails_without_403(tmp_path: Path) -> None:
    result = _run_launcher_sh_with_stub_gh(tmp_path, 'echo \'{"login": "someone"}\'; exit 0')
    assert result.returncode == 4
    assert "IDENTITY_PREFLIGHT_FAILED" in result.stdout + result.stderr


# --- inventory ----------------------------------------------------------------
def test_inventory_tracks_opencode() -> None:
    text = INVENTORY.read_text(encoding="utf-8")
    assert "'muse', 'opencode'" in text
