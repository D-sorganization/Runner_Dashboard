"""Contracts for the vendored, report-only PR body lint (public repo: no internal reusable call)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml

from scripts.fork_pr_runner_guard import (
    SAME_REPO_GUARD,
    dotted,
    find_violations,
    normalize,
    requires_conjunct,
    split_top_level,
)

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


def test_lint_scripts_are_skipped_with_a_warning_until_they_reach_base() -> None:
    """Bootstrap: base has no vendored script before this change merges; report-only must not fail."""
    run = _step("closing reference")["run"]
    assert "::warning::" in run
    assert "GITHUB_STEP_SUMMARY" in run


def test_pr_metadata_reaches_scripts_through_env_not_shell_interpolation() -> None:
    assert all("github.event.pull_request" not in str(step.get("run", "")) for step in _steps())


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
