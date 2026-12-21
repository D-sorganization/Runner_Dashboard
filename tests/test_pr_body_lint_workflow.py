"""Contracts for the vendored, report-only PR body lint (public repo: no internal reusable call)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from bash_host import require_bash

from scripts import check_pr_closes_link
from scripts.check_pr_closes_link import Outcome
from scripts.fork_pr_runner_guard import (
    SAME_REPO_GUARD,
    dotted,
    find_violations,
    normalize,
    requires_conjunct,
    split_top_level,
)
from shared_scripts import pr_closing_ref

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "pr-body-lint.yml"
UNTRUSTED_REFS = ("head.sha", "head.ref", "refs/pull/", "/merge")

# Mirror of the verify-action-pin-uniformity gate in ci-standard.yml (#390):
# a vendored workflow that copies a stale pin turns ci-health-check red.
GUARDED_ACTIONS = frozenset(
    {
        "checkout",
        "setup-python",
        "setup-node",
        "github-script",
        "upload-artifact",
        "download-artifact",
        "create-github-app-token",
    }
)
_PINNED_ACTION = re.compile(r"uses:\s+actions/([a-z-]+)@([0-9a-f]{40})")

# The closes-waiver label and the PR title/body are both mutable after a PR is
# opened, so the linter has to re-evaluate on every mutation that can change the
# verdict. `labeled`/`unlabeled` in particular make the waiver usable at all.
REQUIRED_TRIGGER_TYPES = {
    "opened",
    "edited",
    "reopened",
    "synchronize",
    "labeled",
    "unlabeled",
    "ready_for_review",
}


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    on = workflow.get("on", workflow.get(True, {}))
    assert isinstance(on, dict)
    return on


def _steps() -> list[dict]:
    return list(_workflow()["jobs"]["lint"]["steps"])


def _step(name_part: str) -> dict:
    return next(step for step in _steps() if name_part in str(step.get("name", "")))


def test_pr_body_lint_is_vendored_report_only_on_the_fleet_label() -> None:
    workflow = _workflow()
    assert set(_triggers(workflow)["pull_request"]["types"]) == REQUIRED_TRIGGER_TYPES
    assert workflow["permissions"] == {"contents": "read", "issues": "read", "pull-requests": "read"}
    job = workflow["jobs"]["lint"]
    assert job["runs-on"] == "d-sorg-fleet"
    assert "uses" not in job  # a public repo cannot call an internal reusable workflow
    assert all("Repository_Management" not in str(step.get("uses", "")) for step in job["steps"])
    commands = "\n".join(str(step.get("run", "")) for step in job["steps"])
    assert "python -m shared_scripts.pr_closing_ref" in commands
    assert "python -m scripts.check_pr_closes_link --report-only" in commands
    assert "continue-on-error" not in WORKFLOW.read_text(encoding="utf-8")
    assert (REPO_ROOT / "shared_scripts" / "pr_closing_ref.py").is_file()


def test_pull_request_event_only_checks_out_the_trusted_base() -> None:
    """pull_request_target is restricted on public repos; no PR-head checkout, no secrets."""
    assert "pull_request_target" not in _triggers(_workflow())
    (step,) = [s for s in _steps() if str(s.get("uses", "")).startswith("actions/checkout@")]
    assert step["with"]["ref"] == "${{ github.event.pull_request.base.sha }}"
    assert step["with"]["persist-credentials"] is False
    assert not any(marker in str(s) for s in _steps() for marker in UNTRUSTED_REFS)
    assert "secrets." not in WORKFLOW.read_text(encoding="utf-8")


def test_absent_prerequisite_reports_skipped_not_warning() -> None:
    """Bootstrap: a skipped prerequisite is its own verdict (#5203 policy).

    The three reportable outcomes must not blur: ``skipped`` (prerequisite
    absent — nothing was evaluated, so NOT a pass), ``warning`` (advisory
    policy verdict, incl. a closes-waiver) and ``error`` (tool failure). The
    skip branches therefore carry the contract's ``outcome=skipped`` token,
    record it in the job summary, and must not reuse ``::warning::``.
    """
    for part in ("closing reference", "closes-link"):
        run = _step(part)["run"]
        skip_lines = [line for line in run.splitlines() if "outcome=skipped" in line or "skip" in line]
        assert skip_lines, f"{part}: no prerequisite-skip branch"
        for line in skip_lines:
            assert f"outcome={Outcome.SKIPPED.value}" in line, f"{part}: skip verdict token missing"
            assert "GITHUB_STEP_SUMMARY" in line, f"{part}: skipped verdict must be recorded, not silent"
            assert "::warning::" not in line, f"{part}: a skip is not a warning"


def test_pr_metadata_is_bound_from_the_event_payload_not_shell_interpolation() -> None:
    assert all("github.event.pull_request" not in str(step.get("run", "")) for step in _steps())
    commands = "\n".join(str(step.get("run", "")) for step in _steps())
    assert "GITHUB_EVENT_PATH" in commands  # event-bound read, not an exported payload


PR_PAYLOAD_ENV_KEYS = frozenset({"PR_TITLE", "PR_BODY", "PR_BODY_JSON", "PR_LABELS_JSON", "PR_AUTHOR"})


def test_steps_never_export_pr_payload_into_the_log_preamble() -> None:
    """Actions echoes every step-level ``env:`` into the run log preamble (#5203 review).

    PR title/body/author therefore must never be env values: the scripts read
    them from ``GITHUB_EVENT_PATH``, which the runner already provides. A
    redaction claim asserted only in a unit test cannot fix a workflow leak, so
    this pins the workflow itself.
    """
    for step in _steps():
        env = step.get("env") or {}
        leaked = set(env) & PR_PAYLOAD_ENV_KEYS
        assert not leaked, f"{step.get('name')}: payload exported to the log preamble: {sorted(leaked)}"
        for value in env.values():
            assert "pull_request.body" not in str(value)
            assert "pull_request.title" not in str(value)
            assert "pull_request.user" not in str(value)


def test_base_probe_compares_an_explicit_contract_version() -> None:
    """The probe asks the base for a declared capability, not for flag substrings.

    A flag grep only checks the direction it enumerates: a base that has every
    flag with different semantics looks compatible. The probe imports the base
    module and reads its explicit ``CONTRACT_VERSION`` marker, so a base that
    cannot be imported is an error rather than a silent "old base" skip; the
    expected version here is the modules' own.
    """
    for part in ("closing reference", "closes-link"):
        step = _step(part)
        run = str(step["run"])
        assert "importlib.import_module" in run  # the marker is read from the module
        assert "CONTRACT_VERSION" in run
        assert "grep -q" not in run  # the asymmetric flag probe is gone
        assert "found=${found}" not in run  # captured stdout is never interpolated
        expected = str((step.get("env") or {}).get("LINT_CONTRACT_VERSION", ""))
        assert expected == str(pr_closing_ref.CONTRACT_VERSION) == str(check_pr_closes_link.CONTRACT_VERSION)


# An old trusted base: the module imports, but it predates the capability marker.
_UNVERSIONED_BASE = """import sys  # old base: no CONTRACT_VERSION marker
"""

# A base that answers the probe with a different contract version.
_MISMATCHED_BASE = """CONTRACT_VERSION = 999
"""

# A broken base: it cannot even be imported, so it must not be mistaken for an
# old one. The quoted text is what an escaping traceback would have leaked.
_BROKEN_BASE = """raise RuntimeError("SENTINEL-BROKEN-BASE /private/checkout/path")
"""

# A base whose probe output is arbitrary text; none of it may reach the log.
_NOISY_BASE = """import sys
print("SENTINEL-RAW-PROBE-STDOUT /private/checkout/path")
raise SystemExit(7)
"""

_NOISY_VERSION_BASE = """CONTRACT_VERSION = "999 SENTINEL-RAW-PROBE-VERSION"
"""

_MATCHING_BASE = """CONTRACT_VERSION = 1
if __name__ == "__main__":
    print("REAL-LINT-RAN")
"""


def _fake_base_module(root: Path, module: str, source: str) -> None:
    path = root.joinpath(*module.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    (path.parent / "__init__.py").write_text("", encoding="utf-8")
    path.write_text(source, encoding="utf-8")


def _run_step(tmp_path: Path, part: str, module: str, source: str | None) -> subprocess.CompletedProcess[str]:
    """Execute one real step script under bash against a fabricated trusted base."""
    step = _step(part)
    if source is not None:
        _fake_base_module(tmp_path, module, source)
    (tmp_path / "event.json").write_text("{}", encoding="utf-8")
    env = {
        "PATH": f"{Path(sys.executable).parent}{os.pathsep}{os.environ['PATH']}",
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "GITHUB_EVENT_PATH": str(tmp_path / "event.json"),
        "GITHUB_REPOSITORY": "D-sorganization/Runner_Dashboard",
        "PR_NUMBER": "5203",
        "LINT_CONTRACT_VERSION": str((step.get("env") or {}).get("LINT_CONTRACT_VERSION", "")),
    }
    return subprocess.run(
        [require_bash(), "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", str(step["run"])],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@pytest.mark.parametrize(
    ("part", "module"),
    [("closing reference", "shared_scripts.pr_closing_ref"), ("closes-link", "scripts.check_pr_closes_link")],
)
@pytest.mark.parametrize(
    ("source", "expected_exit", "expected_text"),
    [
        (None, 0, "outcome=skipped code=prereq_absent"),
        (_UNVERSIONED_BASE, 0, "base=unversioned"),
        (_BROKEN_BASE, 2, "outcome=error code=probe_failed"),
        (_MISMATCHED_BASE, 2, "outcome=error code=contract_mismatch"),
        (_MATCHING_BASE, 0, "REAL-LINT-RAN"),
    ],
)
def test_base_probe_reads_the_contract_version(
    tmp_path: Path, part: str, module: str, source: str | None, expected_exit: int, expected_text: str
) -> None:
    """Execute the real step script against a fabricated trusted base.

    An unversioned base must skip explicitly (never assumed compatible), a base
    that cannot be imported must be a red error (not the same skip), a base
    declaring another version must be a red error, and only a matching base may
    reach the lint command.
    """
    completed = _run_step(tmp_path, part, module, source)
    assert completed.returncode == expected_exit, completed.stderr
    assert expected_text in completed.stdout, completed.stdout
    if source is not _MATCHING_BASE:
        assert "REAL-LINT-RAN" not in completed.stdout


def test_broken_qualified_base_is_distinct_from_a_known_old_base(tmp_path: Path) -> None:
    """A base that cannot be imported is an error; only an importable base
    without the marker is an "unversioned" skip.

    Both states used to collapse into the same empty-result skip, so a broken
    validator looked exactly like a repository that predates the marker.
    """
    old = _run_step(tmp_path, "closing reference", "shared_scripts.pr_closing_ref", _UNVERSIONED_BASE)
    assert old.returncode == 0
    assert "base=unversioned" in old.stdout

    broken = _run_step(tmp_path, "closing reference", "shared_scripts.pr_closing_ref", _BROKEN_BASE)
    assert broken.returncode == 2
    assert "outcome=error code=probe_failed" in broken.stdout
    assert "base=unversioned" not in broken.stdout


def test_probe_diagnostics_never_echo_captured_output(tmp_path: Path) -> None:
    """A failure line is a fixed string plus field names, never the probe's stdout."""
    broken = _run_step(tmp_path, "closing reference", "shared_scripts.pr_closing_ref", _NOISY_BASE)
    assert broken.returncode == 2
    assert "code=probe_failed" in broken.stdout
    assert "SENTINEL-RAW" not in broken.stdout + broken.stderr

    mismatched = _run_step(tmp_path, "closing reference", "shared_scripts.pr_closing_ref", _NOISY_VERSION_BASE)
    assert mismatched.returncode == 2
    assert "code=contract_mismatch" in mismatched.stdout
    assert "field=contract_version" in mismatched.stdout
    assert "expected=1" in mismatched.stdout
    assert "SENTINEL-RAW" not in mismatched.stdout + mismatched.stderr


def test_pr_body_lint_does_not_trigger_on_merge_group() -> None:
    """Merge-queue runs must never evaluate a PR body (#5179)."""
    on = _triggers(_workflow())
    assert "merge_group" not in on


def test_lint_job_guarded_against_merge_group_event() -> None:
    """Defence in depth: a merge_group payload must skip the reusable call.

    The reusable caller inherits the parent event, so an explicit guard keeps
    the merge queue a no-op even if a future edit adds merge_group to `on`.

    The fork half is asserted through ``requires_conjunct`` against the repo's
    own ``SAME_REPO_GUARD`` instead of by substring: the bare same-repo
    comparison alone satisfies a substring check yet is rejected by
    ``test_fork_pr_runner_guard.py``, which is how a head went red carrying a
    green copy of this suite (#5203 review P2).
    """
    job = _workflow()["jobs"]["lint"]
    guard = str(job.get("if", ""))
    assert "github.event_name != 'merge_group'" in guard
    assert requires_conjunct(job.get("if"), SAME_REPO_GUARD)  # canonical fork half


def test_waiver_label_changes_retrigger_the_lint() -> None:
    """`closes-waiver` is added after a PR opens, so `labeled` is load-bearing.

    Without it a waived PR can never turn its failing verdict into a passing
    one, which makes the waiver branch of the #5179 rule unreachable in CI.
    """
    types = set(_triggers(_workflow())["pull_request"]["types"])
    assert {"labeled", "unlabeled"} <= types


def test_guarded_action_pins_stay_uniform_across_workflows() -> None:
    """Every guarded action resolves to one SHA fleet-wide, as ci-health-check demands.

    The vendored workflow copies pins from main; a stale copy (e.g. an old
    setup-python SHA) fails verify-action-pin-uniformity for the whole PR.
    """
    pins: dict[str, set[str]] = {action: set() for action in GUARDED_ACTIONS}
    for workflow_file in sorted((REPO_ROOT / ".github" / "workflows").glob("*.yml")):
        for line in workflow_file.read_text(encoding="utf-8").splitlines():
            match = _PINNED_ACTION.search(line)
            if match and match.group(1) in pins:
                pins[match.group(1)].add(match.group(2))
    drifted = {action: sorted(shas) for action, shas in pins.items() if len(shas) > 1}
    assert not drifted, f"actions/{drifted} carry inconsistent SHA pins across .github/workflows"


def test_tee_steps_run_under_explicit_bash_with_pipefail() -> None:
    """A command failing inside `cmd | tee` must not exit 0 because tee won (#5203).

    Actions' bare `run:` default on Linux is `bash -e` *without* pipefail, so a
    tool error (exit 2) would vanish into a green step — blurring an error with
    a pass. Every tee step needs the explicit bash shell and its own
    `set -euo pipefail`.
    """
    tee_steps = [step for step in _steps() if "| tee" in str(step.get("run", ""))]
    assert tee_steps, "pr-body-lint lost its tee steps — keep this pin meaningful"
    for step in tee_steps:
        name = str(step.get("name", ""))
        assert step.get("shell") == "bash", f"{name}: tee step needs shell: bash"
        run = str(step.get("run", ""))
        assert re.search(r"^set -euo pipefail$", run, re.MULTILINE), f"{name}: tee step missing pipefail"


def test_pr_body_lint_is_advisory_and_never_a_required_check() -> None:
    """A workflow the PR itself can edit must never gate merging (#5203 policy).

    `pull_request` runs this file from the PR's own revision, so as a required
    status check it would be a gate the PR controls — it could weaken or fake
    its own verdict. The disposition is pinned three ways: the check name is
    absent from every required-context registry in the repo, and the workflow
    documents the prohibition so a reader cannot mistake it for a gate.
    """
    policy = json.loads((REPO_ROOT / "config" / "required_status_checks_policy.json").read_text(encoding="utf-8"))
    supplement = json.loads(
        (REPO_ROOT / "config" / "repository_rulesets" / "required-status-checks-supplement.json").read_text(
            encoding="utf-8"
        )
    )
    contexts = {entry["context"] for entry in policy["required_contexts"]}
    contexts |= {
        check["context"]
        for rule in supplement["rules"]
        for check in (rule.get("parameters") or {}).get("required_status_checks") or []
    }
    assert "PR Body Lint" not in contexts
    assert not any("pr-body-lint" in context.lower().replace(" ", "-") for context in contexts)
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "required status check" in text  # the documented prohibition
    assert "never" in text.lower()
    assert "--report-only" in text  # the policy verdict itself stays advisory


def test_verdict_lines_carry_a_stable_identifier() -> None:
    """Every verdict line the workflow itself prints identifies the PR (#5203 item 4).

    Log noise and injection surface both vanish when lines carry stable ids
    (pr=…, check=…, outcome=…) instead of echoing contributor text.
    """
    for part in ("closing reference", "closes-link"):
        run = _step(part)["run"]
        verdict_lines = [line for line in run.splitlines() if "outcome=" in line]
        assert verdict_lines, f"{part}: no verdict line"
        for line in verdict_lines:
            assert "pr=" in line and "${PR_NUMBER}" in line, f"{part}: verdict line lacks a stable identifier"


# --- fork-guard behavioural contract (#5203) ------------------------------------
# The lint job runs on the self-hosted fleet label, so its if: must carry the
# canonical SAME_REPO_GUARD conjunct. The rejected head (60de850b) shipped the
# bare comparison half instead; substring checks stayed green there, so these
# assertions evaluate the conjuncts against synthetic payloads: each fails on
# the bare form's own semantics (no canonical conjunct to accept through, a
# null-propagation refusal instead of a named one, and a merge_group payload
# silently nulled rather than dispatched through the guard).

_REPO = "D-sorganization/Runner_Dashboard"
_FORK = "contributor/Runner_Dashboard"
_MERGE_GROUP_CONJUNCT = normalize("github.event_name != 'merge_group'")
_BARE_COMPARISON = "github.event.pull_request.head.repo.full_name == github.repository"


def _github(event_name: str, head_repo: str | None) -> dict[str, Any]:
    """Synthetic ``github`` context: a same-repo PR, a fork PR, or merge_group."""
    event: dict[str, Any] = {}
    if head_repo is not None:
        event["pull_request"] = {"head": {"repo": {"full_name": head_repo}}}
    return {"event_name": event_name, "event": event, "repository": _REPO}


def _operand(token: str, github: dict[str, Any]) -> Any:
    if token.startswith("'"):
        assert token.endswith("'") and len(token) > 1, token
        return token[1:-1]
    parts = dotted(token).split(".")
    assert parts[0] == "github", token
    value: Any = github
    for part in parts[1:]:
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _term(text: str, github: dict[str, Any]) -> bool:
    """One equality/inequality/comparison-negation term, GitHub null semantics.

    Property access on a missing key yields None; a None operand compares False
    against any string, and ``!`` negates truthiness — same as the runner.
    """
    if text.startswith("!"):
        value = _operand(text[1:], github)
        return value is None or value is False or value == ""
    match = re.fullmatch(r"(.+) (==|!=) (.+)", text)
    assert match, f"fork-guard test evaluator: unsupported term {text!r}"
    equal = _operand(match.group(1), github) == _operand(match.group(3), github)
    return equal if match.group(2) == "==" else not equal


def _conjuncts(condition: str, github: dict[str, Any]) -> list[tuple[str, bool]]:
    """Each top-level ``&&`` conjunct as (normalised text, truthiness), in order."""
    results: list[tuple[str, bool]] = []
    for part in split_top_level(normalize(condition), "&&"):
        terms = split_top_level(normalize(part), "||")
        results.append((normalize(part), any(_term(term, github) for term in terms)))
    return results


def _verdict(condition: str, github: dict[str, Any]) -> tuple[bool, str | None]:
    """(dispatched, first refusing conjunct) — GitHub short-circuits ``&&`` left to right."""
    for conjunct, ok in _conjuncts(condition, github):
        if not ok:
            return False, conjunct
    return True, None


def test_same_repo_pull_request_is_accepted_by_the_canonical_conjunct() -> None:
    """A valid same-repo PR is dispatched, through the labelled conjunct it needs."""
    job = _workflow()["jobs"]["lint"]
    assert requires_conjunct(job.get("if"), SAME_REPO_GUARD)
    accepted, refused = _verdict(str(job.get("if", "")), _github("pull_request", _REPO))
    assert accepted and refused is None
    assert job["runs-on"] == "d-sorg-fleet"  # the fleet label the guard protects


def test_fork_pull_request_is_refused_and_names_the_fork_guard(tmp_path: Path) -> None:
    """A fork PR is skipped by the canonical conjunct, never by an accident.

    On the bare comparison the same payload is refused too, but by a conjunct the
    fleet guard does not recognise — which is the silent failure this pins. The
    enforcement side is asserted in the same test: with the canonical conjunct
    removed, ``find_violations`` must report the job and name the fork guard, so
    a removal can never dispatch quietly.
    """
    job = _workflow()["jobs"]["lint"]
    accepted, refused = _verdict(str(job.get("if", "")), _github("pull_request", _FORK))
    assert not accepted
    assert refused == normalize(SAME_REPO_GUARD)

    unguarded = _workflow()
    unguarded["jobs"]["lint"]["if"] = _BARE_COMPARISON
    (tmp_path / "pr-body-lint.yml").write_text(yaml.safe_dump(unguarded), encoding="utf-8")
    violations = find_violations(tmp_path)
    assert len(violations) == 1
    assert "fork guard" in violations[0]
    assert normalize(SAME_REPO_GUARD) in violations[0]


def test_merge_group_payload_never_dispatches_the_lint_guard() -> None:
    """merge_group runs no job at all, and the canonical conjunct is why.

    The guard's ``!github.event.pull_request`` half must carry a non-PR event
    through as True, leaving exactly one refusing conjunct: the explicit
    ``github.event_name != 'merge_group'`` check. On the bare form the head
    comparison also refuses there (null == repository is false), so merge_group
    would be skipped by accident — which is exactly what the conjunct exists for.
    """
    job = _workflow()["jobs"]["lint"]
    conjuncts = _conjuncts(str(job.get("if", "")), _github("merge_group", None))
    assert conjuncts[0] == (normalize(SAME_REPO_GUARD), True)
    assert [text for text, ok in conjuncts if not ok] == [_MERGE_GROUP_CONJUNCT]
