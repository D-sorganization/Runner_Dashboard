"""Static hygiene checks for `.github/workflows/*.yml`.

These tests enforce two CI invariants for every GitHub Actions workflow:

1. The workflow has a top-level ``concurrency:`` block, so concurrent triggers
   on the same ref do not pile up duplicate runs.
2. Every job in the workflow has ``timeout-minutes`` set, so a hung job cannot
   monopolize a self-hosted runner indefinitely.

Reusable-workflow caller jobs (``uses:`` without ``steps:``) are exempt from
the timeout requirement — the called workflow owns the timeout for its own
jobs and GitHub Actions does not honor ``timeout-minutes`` on a caller job.

Tracking: issue #429.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml
from bash_host import as_bash_path, require_bash

_WORKFLOWS_DIR = Path(__file__).parent.parent / ".github" / "workflows"
_PR_ONLY_CANCEL = "${{ github.event_name == 'pull_request' }}"
_PR_OR_MAIN_PUSH_CANCEL = (
    "${{ github.event_name == 'pull_request' || github.event_name == 'push' && github.ref == 'refs/heads/main' }}"
)
_POLICY_PATH = Path(__file__).parent.parent / "config" / "workflow_concurrency_policy.json"
_PR_TRIGGER_KEYS = ("pull_request", "pull_request_target")
_PR_GROUP_TOKENS = (
    "github.ref",
    "github.head_ref",
    "github.event.pull_request.number",
    "github.event.pull_request.head.sha",
    "github.event.number",
)

_CANCEL_FALSE_ALLOWLIST: dict[str, str] = {
    "reusable-pr-cap.yml": (
        "PR-cap metadata reporting and its one-shot comment must finish "
        "without cancellation during a potentially committed POST."
    ),
    "arm-cap-reconcile.yml": (
        "Armed-PR inventory reconcile must finish SQLite inventory sync before optional disarm dispatch; "
        "cancel mid-run risks cap drift."
    ),
    "collate-changes.yml": (
        "Batch collation updates one rolling bot PR; cancel mid-run leaves bot/collate-changes inconsistent "
        "and recreates cancelled main runs from overlap."
    ),
    "conflict-disarm.yml": (
        "Conflict disarm must finish PR label and queue mutations; cancel mid-run risks half-applied disarm state."
    ),
    "deploy-qualified-release.yml": "A root transaction must run to commit or rollback; never interrupt it mid-stream.",
    "release.yml": "Publishes release artifacts and tags; never interrupt a release mid-stream.",
    "main-ci-auto-release.yml": (
        "Single-flight publish on d-sorg-fleet; cancel-in-progress would abort every in-flight release "
        "on a busy main and starve auto-deploy."
    ),
    "ci-slo-check.yml": (
        "Read-only SLO snapshot and stall alarm must finish GitHub API reads; cancel-in-progress would "
        "discard partial metrics without reducing queue load."
    ),
    "recurring-scan.yml": (
        "Cursor read-scan-push to bot/recurring-scan-state must finish; cancel mid-run risks a corrupt "
        "cursor or a lost heartbeat."
    ),
    "merge-shepherd.yml": (
        "At most one shepherd pass per repo; overlapping cron ticks must not cancel an in-flight arm batch."
    ),
}

_SINGLETON_GROUP_ALLOWLIST: dict[str, str] = {
    "Agent-Fleet-Dashboard.yml": "Scheduled singleton refresh; a newer refresh supersedes older work.",
    "Agent-Lease-Reaper.yml": "Scheduled singleton cleanup; overlapping runs should collapse.",
    "agent-panel-review.yml": "One panel review worker should own the review queue at a time.",
    "Agent-Redundant-PR-Closer.yml": "Singleton closer avoids competing PR-close decisions.",
    "ci-nightly.yml": "Nightly singleton; only one nightly run should occupy the fleet.",
    "issue-taxonomy-backfill.yml": "Backfill is an explicit singleton maintenance workflow.",
    "taxonomy-rollout.yml": "Taxonomy rollout is a singleton governance workflow.",
    "util-queued-job-reaper.yml": "Queue reaper is a singleton maintenance workflow with a max-cancel cap.",
    "merge-shepherd.yml": "Scheduled merge shepherd; singleton per repository.",
}


def _workflow_files() -> list[Path]:
    files = sorted(_WORKFLOWS_DIR.glob("*.yml"))
    assert files, f"No workflow files found under {_WORKFLOWS_DIR}"
    return files


def _load_workflow(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name}: top-level YAML must be a mapping"
    return data


def _triggers(data: dict) -> dict | str | list:
    return data.get(True) or data.get("on") or {}


def _has_trigger(data: dict, name: str) -> bool:
    triggers = _triggers(data)
    if isinstance(triggers, str):
        return triggers == name
    if isinstance(triggers, list):
        return name in triggers
    if isinstance(triggers, dict):
        return name in triggers
    return False


def _workflow_triggers(path: Path) -> dict:
    data = _load_workflow(path)
    triggers = data.get("on")
    if triggers is None and True in data:
        triggers = data[True]
    assert isinstance(triggers, dict), f"{path.name}: workflow `on:` block must be a mapping"
    return triggers


def _load_concurrency_policy() -> dict[str, dict[str, str]]:
    data = json.loads(_POLICY_PATH.read_text(encoding="utf-8"))
    assert isinstance(data, dict), "workflow concurrency policy must be a JSON object"
    return data


def _is_reusable_caller(job_body: dict) -> bool:
    """A reusable-workflow caller has ``uses:`` and no ``steps:``.

    GitHub Actions does not honor ``timeout-minutes`` on caller jobs — the
    timeout lives on the called workflow's own jobs.
    """
    return "uses" in job_body and "steps" not in job_body


_LOCAL_ACTION_PREFIX = "./.github/actions/"
_CHECKOUT_ACTION_MARKERS = (
    "actions/checkout",
    "actions/checkout@v",
)


def _step_is_checkout(step: dict) -> bool:
    uses = str(step.get("uses", ""))
    return any(marker in uses for marker in _CHECKOUT_ACTION_MARKERS)


def _local_action_violations(workflow_path: Path) -> list[str]:
    """Local composite actions require a prior checkout on the runner workspace."""
    data = _load_workflow(workflow_path)
    violations: list[str] = []
    for job_id, job in (data.get("jobs") or {}).items():
        if _is_reusable_caller(job or {}):
            continue
        saw_checkout = False
        for step in (job or {}).get("steps") or []:
            if _step_is_checkout(step):
                saw_checkout = True
            uses = str(step.get("uses", ""))
            if uses.startswith(_LOCAL_ACTION_PREFIX) and not saw_checkout:
                violations.append(f"{workflow_path.name}::{job_id}::{step.get('name', uses)}")
    return violations


_GUARD_ACTION = "./.github/actions/merge-queue-ref-guard"


def _composite_guard_followed_by_repo_steps(workflow_path: Path) -> list[str]:
    """The guard composite sparse-checkouts; later repo steps would see an empty tree."""
    data = _load_workflow(workflow_path)
    violations: list[str] = []
    for job_id, job in (data.get("jobs") or {}).items():
        if _is_reusable_caller(job or {}):
            continue
        steps = (job or {}).get("steps") or []
        for index, step in enumerate(steps):
            if _GUARD_ACTION not in str(step.get("uses", "")):
                continue
            for later in steps[index + 1 :]:
                if later.get("run") or str(later.get("uses", "")).startswith(_LOCAL_ACTION_PREFIX):
                    violations.append(f"{workflow_path.name}::{job_id}::{step.get('name', _GUARD_ACTION)}")
                    break
    return violations


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_merge_queue_ref_guard_composite_is_not_followed_by_repo_steps(workflow_path: Path) -> None:
    """Guard composite re-sparse-checkouts; inline bash when later steps need the tree (#2886)."""
    violations = _composite_guard_followed_by_repo_steps(workflow_path)
    assert not violations, (
        "merge-queue-ref-guard composite sparse-checkouts the workspace; use inline "
        "bash .github/scripts/merge-queue-ref-guard.sh after a full checkout instead. "
        f"Violations: {violations}"
    )


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_checkout_precedes_local_github_actions(workflow_path: Path) -> None:
    """``uses: ./.github/actions/*`` must run only after ``actions/checkout`` (#2886)."""
    violations = _local_action_violations(workflow_path)
    assert not violations, (
        "Local composite actions need action.yml on disk; checkout (sparse "
        "``.github/actions`` is fine) must come first, or inline the script. "
        f"Violations: {violations}"
    )


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_workflow_has_concurrency_block(workflow_path: Path) -> None:
    """Every workflow must declare a top-level ``concurrency:`` group.

    Without it, repeated triggers (e.g. rapid pushes, schedule overlap) can
    pile up duplicate runs and starve self-hosted runners.
    """
    data = _load_workflow(workflow_path)
    assert "concurrency" in data, (
        f"{workflow_path.name}: missing top-level `concurrency:` block. "
        f"Add `concurrency: {{ group: ${{{{ github.workflow }}}}-${{{{ github.ref }}}}, "
        f"cancel-in-progress: true }}` (use `cancel-in-progress: false` for "
        f"deploy/release/repair flows)."
    )
    block = data["concurrency"]
    assert isinstance(block, dict), f"{workflow_path.name}: `concurrency:` must be a mapping with `group:`."
    assert block.get("group"), f"{workflow_path.name}: `concurrency.group` must be a non-empty string."
    assert "cancel-in-progress" in block, (
        f"{workflow_path.name}: `concurrency.cancel-in-progress` must be set "
        f"(true for fast-forward CI, false for deploy/release/repair flows)."
    )


def test_cancel_false_allowlist_is_documented_and_current() -> None:
    """Any false cancel exception must be explicit and carry a rationale."""
    false_cancel = []
    for workflow_path in _workflow_files():
        block = _load_workflow(workflow_path)["concurrency"]
        if block.get("cancel-in-progress") is False:
            false_cancel.append(workflow_path.name)

    assert sorted(false_cancel) == sorted(_CANCEL_FALSE_ALLOWLIST), (
        "Workflows with cancel-in-progress: false must be documented in "
        "_CANCEL_FALSE_ALLOWLIST with a release/deploy/PR-write rationale."
    )
    for workflow, reason in _CANCEL_FALSE_ALLOWLIST.items():
        assert reason and len(reason) >= 20, f"{workflow}: allowlist rationale is too thin"


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_pr_triggered_workflows_cancel_superseded_runs(workflow_path: Path) -> None:
    """PR workflows must cancel superseded runs unless explicitly allowlisted."""
    data = _load_workflow(workflow_path)
    if not (_has_trigger(data, "pull_request") or _has_trigger(data, "pull_request_target")):
        return
    if workflow_path.name in _CANCEL_FALSE_ALLOWLIST:
        return

    block = data["concurrency"]
    # Deploy-blocking workflows cancel only superseded PR runs, never main pushes.
    assert block.get("cancel-in-progress") is True or block.get("cancel-in-progress") in (
        _PR_ONLY_CANCEL,
        _PR_OR_MAIN_PUSH_CANCEL,
    ), (
        f"{workflow_path.name}: PR-triggered workflows must cancel superseded "
        "runs unless they are documented in _CANCEL_FALSE_ALLOWLIST."
    )


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_pr_concurrency_groups_do_not_collapse_all_prs(workflow_path: Path) -> None:
    """PR workflow groups should distinguish PR/ref unless intentionally singleton."""
    data = _load_workflow(workflow_path)
    if not (_has_trigger(data, "pull_request") or _has_trigger(data, "pull_request_target")):
        return
    if workflow_path.name in _SINGLETON_GROUP_ALLOWLIST:
        return

    group = str(data["concurrency"].get("group") or "")
    assert "github.ref" in group or "pull_request.number" in group or "github.head_ref" in group, (
        f"{workflow_path.name}: PR-triggered concurrency group must include "
        "github.ref, github.head_ref, or github.event.pull_request.number "
        "unless documented as a singleton."
    )


_EVENT_TIMEOUT = re.compile(r"\$\{\{ github\.event_name == 'merge_group' && (\d+) \|\| (\d+) \}\}")


def _timeout_minutes_values(timeout: object) -> tuple[int, ...]:
    """Every value a job's ``timeout-minutes`` can take; empty when unrecognised.

    Accepts a plain integer, or the one event-dependent form used here:
    ``(merge_group cap, cap for every other event)``.
    """
    if isinstance(timeout, int):
        return (timeout,)
    match = _EVENT_TIMEOUT.fullmatch(timeout) if isinstance(timeout, str) else None
    return tuple(int(value) for value in match.groups()) if match else ()


@pytest.mark.parametrize(
    "workflow_path",
    _workflow_files(),
    ids=lambda p: p.name,
)
def test_workflow_jobs_have_timeout_minutes(workflow_path: Path) -> None:
    """Every job (except reusable-workflow callers) must set ``timeout-minutes``.

    Sane defaults: lint/quality 10, tests 20, integration 30, deploy 15.
    Without an explicit timeout, GitHub Actions defaults to 360 minutes
    (6 hours), which can trap a self-hosted runner on a hung job.
    """
    data = _load_workflow(workflow_path)
    jobs = data.get("jobs") or {}
    assert jobs, f"{workflow_path.name}: workflow has no `jobs:` block"

    missing: list[str] = []
    for job_name, job_body in jobs.items():
        job_body = job_body or {}
        if _is_reusable_caller(job_body):
            continue
        timeout = job_body.get("timeout-minutes")
        if timeout is None:
            missing.append(job_name)
            continue
        minutes = _timeout_minutes_values(timeout)
        assert minutes and all(value > 0 for value in minutes), (
            f"{workflow_path.name}: job `{job_name}` has invalid "
            f"`timeout-minutes: {timeout!r}` — must be a positive integer "
            "or the merge_group/other-events integer pair."
        )

    assert not missing, (
        f"{workflow_path.name}: jobs missing `timeout-minutes`: {missing}. "
        f"Add `timeout-minutes:` under each job (lint/quality 10, tests 20, "
        f"integration 30, deploy 15)."
    )


def test_workflow_concurrency_policy_references_real_workflows() -> None:
    """Issue #689: exception allowlists must stay explicit and maintainable."""
    policy = _load_concurrency_policy()
    workflow_names = {path.name for path in _workflow_files()}

    for policy_name, entries in policy.items():
        assert isinstance(entries, dict), f"{policy_name} must map workflow filenames to rationale strings."
        for workflow_name, rationale in entries.items():
            assert workflow_name in workflow_names, f"{policy_name}: unknown workflow `{workflow_name}` in policy file."
            assert isinstance(rationale, str) and rationale.strip(), (
                f"{policy_name}: `{workflow_name}` must have a non-empty rationale."
            )


def test_pr_workflows_use_cancel_in_progress_true_or_documented_exception() -> None:
    """Issue #689: PR-triggered workflows should cancel superseded runs by default."""
    policy = _load_concurrency_policy()
    false_allowlist = policy["cancel_in_progress_false_allowlist"]

    for workflow_path in _workflow_files():
        triggers = _workflow_triggers(workflow_path)
        if not any(key in triggers for key in _PR_TRIGGER_KEYS):
            continue
        concurrency = _load_workflow(workflow_path)["concurrency"]
        cancel_in_progress = concurrency["cancel-in-progress"]
        if cancel_in_progress is False:
            assert workflow_path.name in false_allowlist, (
                f"{workflow_path.name}: PR-triggered workflow has `cancel-in-progress: false` "
                f"but is not documented in `{_POLICY_PATH.name}`."
            )


def test_pr_workflow_concurrency_groups_are_pr_scoped_or_documented_singletons() -> None:
    """Issue #689: PR concurrency groups must not collapse unrelated PRs by accident."""
    policy = _load_concurrency_policy()
    singleton_allowlist = policy["pr_concurrency_singleton_allowlist"]

    for workflow_path in _workflow_files():
        triggers = _workflow_triggers(workflow_path)
        if not any(key in triggers for key in _PR_TRIGGER_KEYS):
            continue
        if workflow_path.name in singleton_allowlist:
            continue
        concurrency = _load_workflow(workflow_path)["concurrency"]
        group = concurrency["group"]
        assert any(token in group for token in _PR_GROUP_TOKENS), (
            f"{workflow_path.name}: PR-triggered workflow uses concurrency group `{group}` "
            "without a PR/ref discriminator. Either scope it by PR/ref or document it in "
            f"`{_POLICY_PATH.name}` as an intentional singleton."
        )


def test_ci_triage_runbook_documents_workflow_concurrency_policy() -> None:
    """Issue #689: operators need one canonical reference for concurrency rules."""
    runbook = (Path(__file__).parent.parent / "docs" / "runbooks" / "ci-failure-triage.md").read_text(encoding="utf-8")

    assert "workflow_concurrency_policy.json" in runbook
    assert "cancel-in-progress: true" in runbook
    assert "PR number" in runbook or "github.ref" in runbook


def test_lint_workflow_references_documented_concurrency_policy() -> None:
    """Issue #689: workflow-only PRs should enforce the same exception policy in lint."""
    lint_workflow = (_WORKFLOWS_DIR / "lint-workflow-files.yml").read_text(encoding="utf-8")

    assert "workflow_concurrency_policy.json" in lint_workflow


def test_the_jules_remediation_suite_stays_retired() -> None:
    """Issues #596/#597, closed out by Repository_Management#1483.

    Those issues asked that automatic CI remediation have exactly one owner, and
    pinned three contracts onto ``Jules-PR-AutoFix.yml`` and
    ``Jules-Control-Tower.yml``: no direct ``workflow_run`` trigger, bounded REST
    verification instead of ``gh pr checks`` polling, and a protected-branch
    guard. All three workflows have since been retired - unowned, last run a
    failure or cancellation, and CI repair in this fleet is now done by the
    Claude and Codex remediation agents, not by the Jules suite.

    The requirement outlives the files, so the assertion is inverted rather than
    deleted: there must be no automatic CI remediation entrypoint here at all.
    Reintroducing one is a deliberate act that should fail this test first.
    """
    for name in (
        "Jules-PR-AutoFix.yml",
        "Jules-Control-Tower.yml",
        "Jules-Auto-Repair.yml",
    ):
        assert not (_WORKFLOWS_DIR / name).exists(), (
            f"{name} was retired by Repository_Management#1483; reinstating it "
            "needs an owner and a fresh decision, not a silent restore"
        )


def test_workflow_linter_false_cancel_allowlist_matches_static_policy() -> None:
    """The workflow-file linter must enforce the same false-cancel exceptions."""
    text = (_WORKFLOWS_DIR / "lint-workflow-files.yml").read_text(encoding="utf-8")
    policy = _load_concurrency_policy()
    false_allowlist = policy["cancel_in_progress_false_allowlist"]

    assert "workflow_concurrency_policy.json" in text
    for workflow in _CANCEL_FALSE_ALLOWLIST:
        assert workflow in false_allowlist, f"{workflow} missing from workflow concurrency policy"
    for stale_exception in (
        "publish-artifacts.yml",
        "publish.yml",
        "deploy.yml",
        "nightly-publish.yml",
    ):
        assert stale_exception not in false_allowlist, f"stale broad exception remains in policy: {stale_exception}"


def test_redundant_pr_closer_f7_contract() -> None:
    """Issue #2895: GITHUB_TOKEN, open PR only, fleet runner, loud failure, summary counts."""
    wf = _WORKFLOWS_DIR / "Agent-Redundant-PR-Closer.yml"
    text = wf.read_text(encoding="utf-8")
    script = (Path(__file__).parent.parent / "scripts" / "close_redundant_agent_prs.py").read_text(encoding="utf-8")
    job = _load_workflow(wf)["jobs"]["close-redundant"]
    cond = str(job.get("if", ""))
    assert "pull_request.state" in cond and "open" in cond
    assert "JULES_APP_ID" not in text and "create-github-app-token" not in text and "github.token" in text
    assert "ubuntu-latest" in str(job["runs-on"]) and "d-sorg-fleet" not in str(job["runs-on"])
    run = next(s for s in job["steps"] if s.get("name") == "Close redundant agent PRs")["run"]
    assert "|| {" not in run and "continuing" not in run and "::error::GITHUB_TOKEN is empty" in run
    assert all(tok in script for tok in ("examined", "closed", "skipped"))
    from scripts.close_redundant_agent_prs import pr_closing_issue_numbers, require_github_token, run_closer

    assert pr_closing_issue_numbers("Refs #5", "Closes #10") == frozenset({10})
    closed: list[int] = []
    run_closer(
        "org/Runner_Dashboard",
        pulls=[
            _redundant_pr_payload(1, "Refs #42", "codex"),
            _redundant_pr_payload(2, "Closes #42", "jules"),
        ],
        dry_run=True,
        agent_filter=None,
        close_pr=lambda *_: None,
        comment=lambda *_: None,
    )
    run_closer(
        "org/Runner_Dashboard",
        pulls=[_redundant_pr_payload(10, "Closes #99", "claude"), _redundant_pr_payload(11, "Closes #99", "jules")],
        dry_run=False,
        agent_filter=None,
        close_pr=lambda _r, n: closed.append(n),
        comment=lambda *_: None,
    )
    assert closed == []
    closed.clear()
    run_closer(
        "org/Runner_Dashboard",
        pulls=[
            _redundant_pr_payload(20, "Closes #99", "jules", head_ref="jules/lane-a", head_sha="abc"),
            _redundant_pr_payload(21, "Closes #99", "jules", head_ref="jules/lane-a", head_sha="abc"),
        ],
        dry_run=False,
        agent_filter=None,
        close_pr=lambda _r, n: closed.append(n),
        comment=lambda *_: None,
    )
    assert closed == [21]
    closed.clear()
    run_closer(
        "org/Runner_Dashboard",
        pulls=[
            _redundant_pr_payload(30, "Closes #99", "codex", head_ref="codex/a"),
            _redundant_pr_payload(31, "Closes #99\nCloses #100", "codex", head_ref="codex/b"),
        ],
        dry_run=False,
        agent_filter=None,
        close_pr=lambda _r, n: closed.append(n),
        comment=lambda *_: None,
    )
    assert closed == []
    import os

    os.environ.pop("GH_TOKEN", None)
    os.environ.pop("GITHUB_TOKEN", None)
    with pytest.raises(SystemExit):
        require_github_token()


def _redundant_pr_payload(
    number: int,
    body: str,
    agent: str,
    *,
    head_ref: str | None = None,
    head_sha: str | None = None,
) -> dict:
    login = "human" if agent == "user" else f"{agent}-bot"
    labels = [{"name": f"agent:{agent}"}] if agent != "user" else []
    branch = head_ref or f"{agent}/lane-{number}"
    head: dict[str, str] = {"ref": branch}
    if head_sha:
        head["sha"] = head_sha
    return {
        "number": number,
        "title": "",
        "body": body,
        "labels": labels,
        "user": {"login": login, "type": "User" if agent == "user" else "Bot"},
        "head": head,
    }


@pytest.mark.parametrize(
    ("dry_run", "agent_filter", "stub_exit", "optional"),
    [
        ("false", "", "0", []),
        ("true", "codex", "0", ["--dry-run", "--agent-filter", "codex"]),
        ("false", "", "17", []),
    ],
)
def test_redundant_closer_optional_arguments_with_only_a_shell_stub(
    tmp_path: Path,
    dry_run: str,
    agent_filter: str,
    stub_exit: str,
    optional: list[str],
) -> None:
    """Capture argv with a shell function; never execute the real PR closer."""
    workflow = _load_workflow(_WORKFLOWS_DIR / "Agent-Redundant-PR-Closer.yml")
    jobs = workflow["jobs"].values()
    step = next(
        step for job in jobs for step in job.get("steps", []) if step.get("name") == "Close redundant agent PRs"
    )
    arguments = tmp_path / "argv.bin"
    bash = require_bash()
    stub = (
        'python3() { printf "%s\\0" "$@" > "$ARGV_OUTPUT"; return "$STUB_EXIT"; };\n'
        'python() { printf "%s\\0" "$@" > "$ARGV_OUTPUT"; return "$STUB_EXIT"; };\n'
    )
    result = subprocess.run(
        [bash, "-c", stub + step["run"]],
        cwd=tmp_path,
        env=os.environ
        | {
            "ARGV_OUTPUT": as_bash_path(arguments),
            "STUB_EXIT": stub_exit,
            "REPO_NAME": "Runner_Dashboard",
            "DRY_RUN_INPUT": dry_run,
            "AGENT_FILTER": agent_filter,
            "GITHUB_TOKEN": "test-token",
            "GH_TOKEN": "test-token",
            "GITHUB_REPOSITORY_OWNER": "D-sorganization",
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == int(stub_exit), (result.stdout, result.stderr)
    actual = [value.decode() for value in arguments.read_bytes().split(b"\0")[:-1]]
    assert actual == ["-m", "scripts.close_redundant_agent_prs", "--repo", "Runner_Dashboard", *optional]
    assert "continuing" not in result.stdout


def test_frontend_non_pr_scope_preserves_all_three_outputs(tmp_path: Path) -> None:
    workflow = _load_workflow(_WORKFLOWS_DIR / "frontend-tests.yml")
    steps = workflow["jobs"]["frontend-scope"]["steps"]
    step = next(s for s in steps if s.get("id") == "scope")
    output = tmp_path / "github-output"
    bash = require_bash()
    # A stub also prevents executing Python if this branch accidentally falls through.
    script = "python() { return 99; };\n" + step["run"]
    result = subprocess.run(
        [bash, "-c", script],
        cwd=tmp_path,
        env=os.environ | {"EVENT_NAME": "push", "GITHUB_OUTPUT": as_bash_path(output)},
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_text().splitlines() == [
        "run_frontend_tests=true",
        "run_staff_e2e=true",
        "run_api_contract=true",
    ]


def test_queued_job_reaper_has_safe_stale_controls() -> None:
    """Issue #688 / #2768: reaper manual runs need dry-run and cancel caps."""
    data = _load_workflow(_WORKFLOWS_DIR / "util-queued-job-reaper.yml")
    dispatch = _triggers(data)["workflow_dispatch"]
    inputs = dispatch["inputs"]

    assert inputs["dry-run"]["default"] == "true"
    assert inputs["max-cancel"]["default"] == "10"

    text = (_WORKFLOWS_DIR / "util-queued-job-reaper.yml").read_text(encoding="utf-8")
    assert "headCommit" in text or "reap_github_workflow_runs.py" in text
    assert "QUEUED_JOB_REAPER_DISABLED" in text


def test_anti_phantom_guard_uses_rest_file_listing() -> None:
    """Fleet runners may have older gh versions without `pr diff --name-only`."""
    text = (_WORKFLOWS_DIR / "anti-phantom-merge.yml").read_text(encoding="utf-8")

    assert "gh pr diff" not in text
    assert 'gh api --paginate "repos/$REPO/pulls/$PR/files"' in text
    assert "--jq '.[].filename'" in text


def test_anti_phantom_guard_uses_reversible_public_fast_lane() -> None:
    """A lightweight public guard must not stall when local pools are drained."""
    workflow = _load_workflow(_WORKFLOWS_DIR / "anti-phantom-merge.yml")
    runs_on = str(workflow["jobs"]["guard"]["runs-on"])

    assert "ubuntu-latest" in runs_on
    assert "CI_RUNNER_MODE" in runs_on
    assert "d-sorg-fleet" in runs_on


def test_anti_phantom_guard_recognizes_dashboard_code_roots() -> None:
    """Feature PR checks must include this repo's real app roots."""
    workflow = (_WORKFLOWS_DIR / "anti-phantom-merge.yml").read_text(encoding="utf-8")
    action = (
        Path(__file__).parent.parent / ".github" / "actions" / "verify-issue-resolution" / "action.yml"
    ).read_text(encoding="utf-8")

    for text in (workflow, action):
        assert "backend/" in text
        assert "frontend/src/" in text
    assert "clients/" in workflow
    assert "^(backend/|clients/|frontend/src/|src/|rust_core/|api/)" in workflow
    assert "phantom_guard_issue_paths.py" in workflow
    assert "phantom_guard_issue_paths.py" in action


def test_pre_push_mypy_dependencies_are_installable() -> None:
    """The mypy pre-push hook must not depend on removed or nonexistent packages."""
    text = (Path(__file__).parent.parent / ".pre-commit-config.yaml").read_text(encoding="utf-8")

    assert "psutil-stubs" not in text
    assert "types-psutil" in text
    assert "language: system" in text
    # The bandit and full-suite pytest arguments once pinned here left pre-push
    # in #1864; tests/test_run_pytest_diff.py pins the diff-scoped hook instead.


def test_commit_stage_gitleaks_scans_staged_changes_only() -> None:
    """#1871 / #4451: gitleaks hook uses the fail-closed wrapper with pre-push range scans."""
    config = yaml.safe_load((Path(__file__).parent.parent / ".pre-commit-config.yaml").read_text(encoding="utf-8"))
    hooks = [hook for repo in config["repos"] for hook in repo.get("hooks", [])]
    gitleaks = next(hook for hook in hooks if hook["id"] == "gitleaks")
    command = " ".join([gitleaks["entry"], *gitleaks.get("args", [])])
    assert "gitleaks_pre_commit.py" in command
    assert gitleaks.get("stages") == ["pre-commit", "pre-push"]


def test_ci_secrets_gitleaks_pr_range_and_full_history() -> None:
    """PR gitleaks scans base..head only; main push keeps full history."""
    text = (_WORKFLOWS_DIR / "ci-secrets.yml").read_text(encoding="utf-8")
    assert "fetch-depth: 0" in text
    assert 'gitleaks" detect' in text or '/gitleaks" detect' in text
    assert "--no-git" not in text
    assert "--log-opts" in text
    assert "pull_request.base.sha" in text
    assert "pull_request.head.sha" in text
    assert "gitleaks (full history scan)" in text
    assert "gitleaks (PR commit range)" in text


def test_ci_secrets_repository_scan_is_scoped_to_checked_out_history() -> None:
    """A bare `gitleaks detect` walks every cached ref, not just the target commit.

    Persistent runners keep `fetch-depth: 0` checkouts, so stale objects from
    unmerged PR branches stay in the clone. Main run 48204195060 flagged
    commit 33272dbe from unmerged PR #5050 -- a leak that never landed on
    main. The repository scan must pass `--log-opts` scoped to the
    checked-out commit's history.
    """
    workflow = _load_workflow(_WORKFLOWS_DIR / "ci-secrets.yml")
    steps = workflow["jobs"]["gitleaks"]["steps"]
    repository_scan = next(step for step in steps if step.get("name") == "Run gitleaks on repository")
    assert "--log-opts HEAD" in repository_scan["run"]


def test_ci_secrets_gitleaks_download_retries_transient_errors() -> None:
    """A single upstream 504 on the release download must not turn main red.

    Main run 42466970725 failed at `curl: (22) ... error: 504` before gitleaks
    ran. Retrying keeps the gate fail-closed: the SHA-256 check still rejects
    anything but the pinned archive.
    """
    text = (_WORKFLOWS_DIR / "ci-secrets.yml").read_text(encoding="utf-8")
    download = next(line for line in text.splitlines() if "curl " in line and "gitleaks.tgz" in line)
    assert "--retry " in download
    assert "--retry-all-errors" in download
    assert 'if [ "$actual" != "$GITLEAKS_SHA256" ]' in text


def test_required_typecheck_job_always_reports_context() -> None:
    """TypeScript typecheck (tsc) is required on main; the job must not be SKIPPED."""
    workflow = _load_workflow(_WORKFLOWS_DIR / "frontend-tests.yml")
    job = workflow["jobs"]["typecheck"]
    assert job.get("if") in (
        None,
        "always() && !cancelled() && needs.frontend-scope.result == 'success'",
    ), "typecheck must not use a job-level `if` that skips the required context"
    assert job["name"] == "TypeScript typecheck (tsc)"


def test_job_level_if_never_references_secrets() -> None:
    """GitHub Actions rejects ``secrets.*`` in workflow-level or job-level ``if:`` (#4300)."""
    violations: list[str] = []
    for path in _workflow_files():
        data = _load_workflow(path)
        workflow_if = data.get("if")
        if workflow_if is not None and "secrets." in str(workflow_if):
            violations.append(f"{path.name}:workflow")
        for job_name, job in (data.get("jobs") or {}).items():
            job_if = (job or {}).get("if")
            if job_if is not None and "secrets." in str(job_if):
                violations.append(f"{path.name}:{job_name}")
    assert not violations, (
        "Workflow-level and job-level `if:` must not reference secrets.*; "
        "gate on missing credentials inside a step or a reusable workflow instead. "
        f"Violations: {violations}"
    )


def test_detect_secrets_runs_on_fork_prs() -> None:
    text = (_WORKFLOWS_DIR / "ci-secrets.yml").read_text(encoding="utf-8")
    job_block = text.split("detect-secrets:", 1)[1].split("gitleaks:", 1)[0]
    assert "head.repo.full_name == github.repository" not in job_block
    assert "ubuntu-latest" in job_block


_REQUIRED_CHECKS_POLICY = Path(__file__).parent.parent / "config" / "required_status_checks_policy.json"


def _required_contexts() -> set[str]:
    data = json.loads(_REQUIRED_CHECKS_POLICY.read_text(encoding="utf-8"))
    contexts = {entry["context"] for entry in data["required_contexts"]}
    assert contexts, "required_status_checks_policy.json lists no contexts"
    return contexts


def test_required_context_workflows_have_no_pull_request_path_filters() -> None:
    """A required status check that cannot run is a permanent merge deadlock.

    Branch protection waits for every required context to report. A path
    filter on ``pull_request`` skips the whole workflow when a PR touches only
    filtered paths, so the context never reports at all - the PR sits BLOCKED
    with zero failures and nothing pending, forever. It is indistinguishable
    from a check that simply has not started yet.

    ``ci-standard.yml`` already documented this reasoning for ``**.md`` but
    never applied it to the remaining entries, so a ``.gitignore``-only or
    ``LICENSE``-only PR was unmergeable.

    ``push`` filters are unaffected - post-merge CI does not gate the required
    context. Filtering by ``types`` is fine too: it cannot skip a workflow
    based on which files a PR touches.
    """
    required = _required_contexts()

    for path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        data = _load_workflow(path)
        jobs = data.get("jobs") or {}
        provided = required & set(jobs)
        if not provided:
            continue

        triggers = _triggers(data)
        if not isinstance(triggers, dict):
            continue
        pull_request = triggers.get("pull_request")
        if not isinstance(pull_request, dict):
            continue

        for key in ("paths", "paths-ignore"):
            assert not pull_request.get(key), (
                f"{path.name} provides required status check(s) "
                f"{sorted(provided)} but filters its `pull_request` trigger on "
                f"`{key}: {pull_request[key]}`. A PR touching only those paths "
                "skips the workflow, so the required context never reports and "
                "the PR can never merge. Remove the filter (keep it on `push` "
                "if post-merge cost matters)."
            )


def test_required_context_workflows_run_in_the_merge_queue() -> None:
    """Every workflow that reports a required context must trigger on merge_group.

    With the merge queue enabled on ``main`` (Repository_Management#1889 /
    #1890), GitHub waits for every required context on the ``merge_group``
    run. A workflow without that trigger never reports there, so every queued
    PR would wait until the queue's check timeout and then be ejected.
    """
    data = json.loads(_REQUIRED_CHECKS_POLICY.read_text(encoding="utf-8"))
    sources = {entry["source_workflow"] for entry in data["required_contexts"]}

    found: set[str] = set()
    for path in sorted(_WORKFLOWS_DIR.glob("*.yml")):
        workflow = _load_workflow(path)
        if workflow.get("name") not in sources:
            continue
        found.add(workflow["name"])
        assert _has_trigger(workflow, "merge_group"), (
            f"{path.name} reports a required status check but has no "
            "`merge_group:` trigger, so the merge queue would wait for it forever."
        )

    assert found == sources, f"no workflow file found for {sorted(sources - found)}"


# ---------------------------------------------------------------------------
# Event-tiered CI Standard (issue #1864, sibling of Repository_Management#1915)
#
# pull_request  -> PR tier: lint, format, type check and fast tests.
# merge_group   -> merge-group tier: slim required gate (#2891).
# push to main  -> post-merge tier: no duplicate heavy jobs; the squash commit
#                  is the tree the merge queue already tested.
# A `changes` job decides the tier and, on pull_request only, whether the PR
# touches any Python surface (the docs-only fast path). `quality-gate` and
# `tests-required` report on every event and fail closed.
# ---------------------------------------------------------------------------

import os  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

_CI_STANDARD = _WORKFLOWS_DIR / "ci-standard.yml"
_HEAVY_SCANNER_STEPS = ("Run bandit security scan", "Security Audit (pip-audit)")
_HEAVY_SCANNER_JOB = "security-scan"
_PYTHON_LANE_JOBS = ("lint", "tests")


def _heavy_scanner_if() -> str:
    return str(_ci_jobs()[_HEAVY_SCANNER_JOB]["if"])


def _ci_jobs() -> dict:
    jobs = _load_workflow(_CI_STANDARD)["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _ci_step(job_id: str, *, name: str | None = None, step_id: str | None = None) -> dict:
    for step in _ci_jobs()[job_id]["steps"]:
        if name is not None and step.get("name") == name:
            return step
        if step_id is not None and step.get("id") == step_id:
            return step
    raise AssertionError(f"ci-standard.yml job {job_id!r} has no step name={name!r} id={step_id!r}")


def _run_step(step: dict, env: dict[str, str]) -> tuple[int, dict[str, str]]:
    """Execute a workflow `run:` script under bash the way Actions does.

    Returns the exit code and whatever the script appended to $GITHUB_OUTPUT.
    """
    with tempfile.TemporaryDirectory() as tmp:
        output_path = Path(tmp) / "github_output"
        output_path.write_text("", encoding="utf-8")
        full_env = {"PATH": os.environ.get("PATH", ""), "GITHUB_OUTPUT": str(output_path), **env}
        result = subprocess.run(
            [require_bash(), "--noprofile", "--norc", "-eo", "pipefail", "-c", step["run"]],
            env=full_env,
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        outputs: dict[str, str] = {}
        for line in output_path.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key, value = line.split("=", 1)
                outputs[key] = value
    return result.returncode, outputs


def _tier_for(event_name: str) -> dict[str, str]:
    code, outputs = _run_step(_ci_step("changes", step_id="tier"), {"EVENT_NAME": event_name})
    assert code == 0, f"tier step failed for {event_name}"
    return outputs


def test_ci_standard_keeps_every_trigger() -> None:
    """The tiers depend on all events still reaching the workflow."""
    data = _load_workflow(_CI_STANDARD)
    for event in ("pull_request", "merge_group", "push", "workflow_dispatch", "schedule"):
        assert _has_trigger(data, event), f"ci-standard.yml lost its `{event}` trigger"


def test_changes_job_runs_on_every_event() -> None:
    """The tier decision must exist on every event, or downstream gates go blind."""
    changes = _ci_jobs()["changes"]
    assert "if" not in changes, "`changes` must not be conditional; every gate reads its outputs"
    outputs = changes["outputs"]
    for key in ("tier", "full_suite", "run_python_tests"):
        assert key in outputs, f"`changes` must output {key!r}"


@pytest.mark.parametrize(
    ("event_name", "tier", "full_suite", "run_python_tests"),
    [
        ("pull_request", "pr", "false", None),  # decided by the scope detector
        ("merge_group", "merge-group", "true", "true"),
        ("workflow_dispatch", "full", "true", "true"),
        ("push", "post-merge", "false", "false"),
        ("schedule", "full", "true", "true"),  # unknown events fail safe to full
    ],
)
def test_tier_per_event(event_name: str, tier: str, full_suite: str, run_python_tests: str | None) -> None:
    outputs = _tier_for(event_name)
    assert outputs.get("tier") == tier
    assert outputs.get("full_suite") == full_suite
    assert outputs.get("run_python_tests") == run_python_tests


def test_docs_only_scope_detector_runs_on_pull_request_only() -> None:
    """The docs-only fast path is a PR optimisation; queue groups can mix PRs."""
    scope = _ci_step("changes", step_id="python-scope")
    assert scope.get("if") == "github.event_name == 'pull_request'", (
        "the docs-only detector must never run (and so never skip) outside pull_request"
    )
    assert _tier_for("merge_group")["run_python_tests"] == "true", "merge_group must never skip the Python lane"


def test_scope_detector_fails_closed_on_truncated_file_listing() -> None:
    """The files API returns at most 100 entries per page; a truncated list is not proof of docs-only."""
    scope = _ci_step("changes", step_id="python-scope")["run"]
    assert "len(files) >= 100" in scope


def test_python_lane_jobs_gate_on_changes_job() -> None:
    jobs = _ci_jobs()
    for job_id in _PYTHON_LANE_JOBS:
        condition = str(jobs[job_id].get("if", ""))
        assert "needs.changes.outputs.run_python_tests == 'true'" in condition, job_id
        assert "changes" in jobs[job_id]["needs"], job_id


def test_heavy_security_scanners_run_on_pull_request_or_schedule_not_merge_group() -> None:
    """Bandit, pip-audit and security-scan must run on PRs (in scope) and nightly, not in the queue."""
    workflow = _load_workflow(_CI_STANDARD)
    assert _has_trigger(workflow, "schedule"), "heavy scanners need a nightly schedule trigger"
    gate = _heavy_scanner_if()
    assert "github.event_name != 'merge_group'" in gate
    assert "github.event_name == 'pull_request'" in gate
    assert "github.event_name == 'schedule'" in gate
    assert "needs.changes.outputs.run_python_tests == 'true'" in gate
    for step_name in _HEAVY_SCANNER_STEPS:
        step_if = str(_ci_step("lint", name=step_name).get("if", ""))
        assert step_if == gate.removeprefix("always() && !cancelled() && "), (
            f"{step_name} must share the security-scan job gate"
        )


def test_pr_tier_runs_fast_tests_and_full_tier_measures_coverage() -> None:
    step = _ci_step("tests", name="Run Python tests")
    assert step["env"]["FULL_SUITE"] == "${{ needs.changes.outputs.full_suite }}"
    run = step["run"]
    assert "--cov=backend" in run
    assert 'if [ "$FULL_SUITE" = "true" ]' in run
    assert "not slow" in run, "the PR tier runs the fast subset"


def test_merge_group_runs_single_test_shard_with_coverage() -> None:
    """merge_group runs one shard with pytest-cov so fail_under applies (#4299)."""
    include = str(_ci_jobs()["tests"]["strategy"]["matrix"]["include"])
    assert 'shards":2}' not in include
    assert 'shards":1}' in include
    run = _ci_step("tests", name="Run Python tests")["run"]
    assert "--cov=backend" in run
    assert "--cov-report=xml" in run


def test_tests_job_timeout_minutes_allows_artifact_upload() -> None:
    """tests job must have timeout >= 25 min so artifact upload is never killed (#4910).

    The merge_group job ran all 18 k tests in 19m45s and was evicted because
    timeout-minutes was exactly 20, leaving no headroom for coverage upload.
    """
    timeout = _ci_jobs()["tests"]["timeout-minutes"]
    minutes = _timeout_minutes_values(timeout)
    assert minutes, f"tests job timeout-minutes={timeout!r} is not a recognised cap"
    assert min(minutes) >= 25, (
        f"tests job timeout-minutes={timeout} is too low; "
        "set it to at least 25 (recommend 30) so artifact upload is not killed "
        "after a full-suite run (#4910)"
    )


def test_tests_job_gets_longer_cap_only_on_merge_group() -> None:
    """The full suite on merge_group gets 45 min; every other event keeps 30 (#4910)."""
    timeout = _ci_jobs()["tests"]["timeout-minutes"]
    assert _timeout_minutes_values(timeout) == (45, 30)


@pytest.mark.parametrize("job_id", ["quality-gate", "tests-required"])
def test_required_aggregates_report_on_every_event(job_id: str) -> None:
    from scripts.check_required_checks_drift import check_job_fails_closed

    job = _ci_jobs()[job_id]
    condition = str(job.get("if", ""))
    assert "always()" in condition, f"{job_id} must run on every event"
    assert "!cancelled()" in condition, f"{job_id} must not run when the workflow is cancelled"
    assert "changes" in job["needs"], f"{job_id} must read the tier decision"
    assert check_job_fails_closed(_CI_STANDARD.read_text(encoding="utf-8"), job_id) == []


def _quality_gate(**env: str) -> int:
    defaults = {
        "CHANGES": "success",
        "HEALTH": "success",
        "TIER": "pr",
        "FULL_SUITE": "false",
        "RUN_PYTHON_TESTS": "true",
        "RESULT_LINT": "success",
        "RESULT_TESTS": "success",
        "RESULT_SECURITY": "success",
        "RESULT_HOLD": "success",
        "RESULT_FRONTEND": "skipped",
        "RESULT_SECRETS": "skipped",  # pragma: allowlist secret
        "RESULT_API_CONTRACT": "skipped",
        "RESULT_DOCKER": "skipped",
        "GITHUB_EVENT_NAME": "pull_request",
    }
    code, _ = _run_step(_ci_step("quality-gate", name="Require every gated job to succeed"), {**defaults, **env})
    return code


def _tests_required(**env: str) -> int:
    defaults = {
        "CHANGES": "success",
        "HEALTH": "success",
        "TIER": "pr",
        "RUN_PYTHON_TESTS": "true",
        "TESTS": "success",
    }
    code, _ = _run_step(_ci_step("tests-required", name="Confirm Python test matrix"), {**defaults, **env})
    return code


def test_quality_gate_requires_hold_label_success_on_pr_and_merge_group() -> None:
    assert _quality_gate(RESULT_HOLD="failure") == 1
    assert _quality_gate(RESULT_HOLD="skipped") == 1
    assert _quality_gate(GITHUB_EVENT_NAME="merge_group", RESULT_HOLD="skipped") == 1
    assert _quality_gate(GITHUB_EVENT_NAME="push", RESULT_HOLD="skipped") == 0
    assert _quality_gate(GITHUB_EVENT_NAME="workflow_dispatch", RESULT_HOLD="skipped") == 0
    assert _quality_gate(GITHUB_EVENT_NAME="schedule", RESULT_HOLD="skipped") == 0


def test_quality_gate_passes_the_pr_tier_when_security_scan_succeeds() -> None:
    assert _quality_gate(RESULT_SECURITY="success") == 0


def test_quality_gate_requires_security_scan_on_pr_python_lane() -> None:
    assert _quality_gate(RESULT_SECURITY="skipped") == 1


def test_quality_gate_requires_heavy_scans_in_the_full_tier() -> None:
    full = {
        "TIER": "full",
        "FULL_SUITE": "true",
        "RESULT_FRONTEND": "success",
        "RESULT_SECRETS": "success",  # pragma: allowlist secret
        "RESULT_API_CONTRACT": "success",
        "RESULT_DOCKER": "success",
    }
    assert _quality_gate(**full, RESULT_SECURITY="success") == 0
    assert _quality_gate(**full, RESULT_SECURITY="skipped") == 1
    assert _quality_gate(**full, RESULT_SECURITY="failure") == 1


def test_quality_gate_fails_closed_on_merge_group_skips() -> None:
    mq = {
        "TIER": "merge-group",
        "FULL_SUITE": "false",
        "GITHUB_EVENT_NAME": "merge_group",
    }
    assert _quality_gate(**mq, RESULT_SECURITY="skipped") == 0
    assert _quality_gate(**dict(mq, RESULT_LINT="skipped")) == 1
    assert _quality_gate(**dict(mq, RESULT_TESTS="cancelled")) == 1


def test_quality_gate_requires_frontend_secrets_api_contract_and_docker_on_merge_group() -> None:
    step = _ci_step("quality-gate", name="Require every gated job to succeed")
    run = step["run"]
    assert "verify_merge_group_companion_checks.py" in run, (
        "quality-gate must invoke verify_merge_group_companion_checks.py on merge_group"
    )
    from scripts.ci.verify_merge_group_companion_checks import REQUIRED_COMPANION_CHECKS

    for required_check in (
        "frontend-required",
        "detect-secrets (baseline diff)",
        "api-contract-regeneration",
        "docker-build-scan",
    ):
        assert required_check in REQUIRED_COMPANION_CHECKS


def test_companion_gate_workflows_have_workflow_call_and_merge_group() -> None:
    for workflow_name in ("frontend-tests.yml", "ci-secrets.yml", "api-contract-regeneration.yml", "docker-build.yml"):
        data = _load_workflow(_WORKFLOWS_DIR / workflow_name)
        triggers = _triggers(data)
        assert "workflow_call" in triggers, f"{workflow_name} must support workflow_call"
        assert "merge_group" in triggers, f"{workflow_name} must support merge_group"


def test_quality_gate_passes_docs_only_pr_and_post_merge_push() -> None:
    skipped = {"RESULT_LINT": "skipped", "RESULT_TESTS": "success", "RESULT_SECURITY": "skipped"}
    assert _quality_gate(**skipped, RUN_PYTHON_TESTS="false") == 0
    assert _quality_gate(**skipped, RUN_PYTHON_TESTS="false", TIER="post-merge") == 0


def test_quality_gate_fails_closed() -> None:
    assert _quality_gate(CHANGES="failure", RUN_PYTHON_TESTS="") == 1
    assert _quality_gate(HEALTH="failure") == 1
    assert _quality_gate(RESULT_LINT="failure") == 1
    assert _quality_gate(RESULT_LINT="skipped") == 1, "lint may only skip when the Python lane is off"
    assert _quality_gate(RESULT_TESTS="failure") == 1


def test_tests_required_reports_on_every_tier() -> None:
    assert _tests_required() == 0
    assert _tests_required(TIER="full") == 0
    assert _tests_required(RUN_PYTHON_TESTS="false", TESTS="skipped") == 0
    assert _tests_required(TIER="post-merge", RUN_PYTHON_TESTS="false", TESTS="skipped") == 0


def test_tests_required_fails_closed() -> None:
    assert _tests_required(CHANGES="failure", RUN_PYTHON_TESTS="", TESTS="skipped") == 1
    assert _tests_required(HEALTH="failure") == 1
    assert _tests_required(TESTS="failure") == 1
    assert _tests_required(TESTS="skipped") == 1, "a skipped matrix only passes when the lane is off"
    assert _tests_required(TIER="full", RUN_PYTHON_TESTS="true", TESTS="skipped") == 1


# --- ci-health-check line cap advisory on pull_request (RD#2730) -------------

_LINECAP_STEP = "Advisory per-file line count (changed sources, reference 500)"


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _linecap_pr_checkout(tmp_path: Path, *, pr_file_lines: int) -> tuple[Path, str]:
    """Build a depth-1 PR checkout like actions/checkout does; return (dir, base_sha)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "backend").mkdir()
    (origin / "backend" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "base")
    base_sha = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "pr")
    (origin / "backend" / "big.py").write_text("x = 1\n" * pr_file_lines, encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "pr")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", "--depth=1", "--branch", "pr", origin.as_uri(), str(work))
    return work, base_sha


def _run_linecap(work: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    full_env = {"PATH": os.environ.get("PATH", ""), "HOME": str(work.parent), **env}
    return subprocess.run(
        [require_bash(), "--noprofile", "--norc", "-e", "-c", _ci_step("ci-health-check", name=_LINECAP_STEP)["run"]],
        cwd=work,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def test_line_cap_pr_path_flags_oversized_changed_file_in_shallow_checkout(tmp_path: Path) -> None:
    work, base_sha = _linecap_pr_checkout(tmp_path, pr_file_lines=501)
    result = _run_linecap(work, {"EVENT_NAME": "pull_request", "BASE_SHA": base_sha})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "backend/big.py" in result.stdout, "the changed-file list must be printed and checked"


def test_line_cap_pr_path_passes_when_changed_file_is_within_cap(tmp_path: Path) -> None:
    work, base_sha = _linecap_pr_checkout(tmp_path, pr_file_lines=500)
    result = _run_linecap(work, {"EVENT_NAME": "pull_request", "BASE_SHA": base_sha})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "backend/big.py" in result.stdout


def _linecap_pr_checkout_multi(tmp_path: Path, *, file_line_counts: list[int]) -> tuple[Path, str]:
    """PR checkout with several changed backend files (each under the 500-line cap)."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    (origin / "backend").mkdir()
    (origin / "backend" / "ok.py").write_text("x = 1\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "base")
    base_sha = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "pr")
    for idx, lines in enumerate(file_line_counts):
        (origin / "backend" / f"part{idx}.py").write_text("x = 1\n" * lines, encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-q", "-m", "pr")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", "--depth=1", "--branch", "pr", origin.as_uri(), str(work))
    return work, base_sha


def test_line_cap_pr_path_ignores_wc_total_aggregate_line(tmp_path: Path) -> None:
    """``wc -l`` on multiple files prints a ``total`` row; it must not trip the cap."""
    work, base_sha = _linecap_pr_checkout_multi(tmp_path, file_line_counts=[300, 300])
    result = _run_linecap(work, {"EVENT_NAME": "pull_request", "BASE_SHA": base_sha})
    assert result.returncode == 0, result.stdout + result.stderr


def test_line_cap_pr_path_fails_closed_when_diff_cannot_be_computed(tmp_path: Path) -> None:
    work, _ = _linecap_pr_checkout(tmp_path, pr_file_lines=10)
    bogus = "0" * 40
    result = _run_linecap(work, {"EVENT_NAME": "pull_request", "BASE_SHA": bogus})
    assert result.returncode != 0, "an unresolvable base must fail the step, not report 'no changed files'"
    missing = _run_linecap(work, {"EVENT_NAME": "pull_request", "BASE_SHA": ""})
    assert missing.returncode != 0


def test_line_cap_step_has_no_error_swallowing_on_the_diff() -> None:
    run = _ci_step("ci-health-check", name=_LINECAP_STEP)["run"]
    diff_lines = [line for line in run.splitlines() if "git diff" in line or "git fetch" in line]
    assert diff_lines, "PR path must fetch and diff the base"
    assert not any("|| true" in line for line in diff_lines)
    assert "set -euo pipefail" in run


def test_pr_size_advisory_job_never_fails_on_over_limit() -> None:
    """pr-size-advisory mirrors scripts/pr_size_gate.py (advisory-only, 2026-11-06)."""
    step = _ci_step("pr-size-advisory", name="Report changed-line count (advisory)")
    run = step["run"]
    assert "scripts/pr_size_gate.py" in run
    assert "--strict" not in run
    assert "advisory only; merge is not blocked" in run
    tail = run.split("REASON=\"${REASON}\" python - <<'PY'")[-1]
    assert "sys.exit(1)" not in tail


_SELF_HOSTED_RUNNER_MARKERS = ("d-sorg-fleet", "self-hosted", "pick-runner")


def _job_can_use_self_hosted(runs_on: object) -> bool:
    text = str(runs_on)
    if "ubuntu-latest" in text and not any(marker in text for marker in _SELF_HOSTED_RUNNER_MARKERS):
        return False
    return any(marker in text for marker in _SELF_HOSTED_RUNNER_MARKERS) or "github-hosted" not in text


def test_self_hosted_jobs_do_not_run_playwright_install_with_deps_or_sudo() -> None:
    """Playwright browser setup must not invoke sudo on self-hosted fleet runners."""
    violations: list[str] = []
    for workflow_path in _workflow_files():
        data = _load_workflow(workflow_path)
        jobs = data.get("jobs") or {}
        for job_name, job in jobs.items():
            if not _job_can_use_self_hosted((job or {}).get("runs-on")):
                continue
            for step in (job or {}).get("steps") or []:
                run = step.get("run") or ""
                if "playwright install" not in run and "playwright install-deps" not in run:
                    continue
                if "ci_install_playwright_browsers.sh" in run:
                    continue
                if "--with-deps" in run or "install-deps" in run or "sudo" in run:
                    violations.append(f"{workflow_path.name}:{job_name}:{step.get('name', 'run')}")

    assert not violations, (
        "Self-hosted-capable jobs must not run Playwright install with --with-deps, "
        "install-deps, or sudo inline. Use scripts/ci_install_playwright_browsers.sh. "
        f"Violations: {violations}"
    )


def test_arm_cap_reconcile_pins_python_instead_of_probing_the_image() -> None:
    """Issue #3891: ubuntu-latest moved to ubuntu-26.04, which has no python3.12/3.11 on PATH.

    The reconcile step needs Python 3.11+ (datetime.UTC), so the job must install a pinned
    interpreter with actions/setup-python before that step instead of relying on the image.
    """
    workflow = _load_workflow(_WORKFLOWS_DIR / "arm-cap-reconcile.yml")
    steps = workflow["jobs"]["reconcile"]["steps"]
    names = [step.get("name") or step.get("uses", "") for step in steps]
    reconcile_index = names.index("Reconcile armed inventory")
    setup_steps = [
        step for step in steps[:reconcile_index] if str(step.get("uses", "")).startswith("actions/setup-python@")
    ]

    assert setup_steps, "arm-cap-reconcile must run actions/setup-python before reconciling"
    assert str(setup_steps[0]["with"]["python-version"]) == "3.12"


def test_ci_standard_top_level_permissions_are_least_privilege() -> None:
    """Issue #3303 (ci-standard slice): every job is token-scoped.

    Precondition: ``ci-standard.yml`` parses to a ``jobs`` mapping.
    Postcondition: the workflow declares top-level read-only ``contents`` and
    ``pull-requests`` (the latter required by the reusable pr-guard caller
    contract) so jobs without a job-level block inherit a read-only token
    instead of the permissive default, and the jobs that read PR files, check
    runs, or call a reusable guard declare exactly those read scopes at job
    level. Jobs that already declare elevated scopes keep them unchanged.
    """
    workflow = _load_workflow(_WORKFLOWS_DIR / "ci-standard.yml")
    top_level_permissions = {"contents": "read", "pull-requests": "read"}
    assert workflow.get("permissions") == top_level_permissions, (
        "ci-standard.yml must declare top-level least-privilege permissions"
    )
    jobs = workflow["jobs"]
    assert jobs["changes"]["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert jobs["pr-guard"]["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert jobs["quality-gate"]["permissions"] == {
        "contents": "read",
        "checks": "read",
        "pull-requests": "read",
    }
    for job_name, job in jobs.items():
        assert "permissions" in job or workflow["permissions"] == top_level_permissions, job_name
