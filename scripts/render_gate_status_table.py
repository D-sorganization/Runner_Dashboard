"""Render the CI gate-status table in ``docs/branch-protection.md`` from repo config.

The table lists every merge gate on ``main`` -- which checks block a merge and
which are advisory -- rendered from ``config/required_status_checks_policy.json``
(the declared source of truth) joined to the workflow files under
``.github/workflows``. Hand-maintained prose drifted from that policy (four of
eight contexts listed, two of them long gone): the failure mode that made
``Gasification_Model#6392`` stale.

Usage::

    python -m scripts.render_gate_status_table --write|--check [--report-only] [--enforce RULE]

``--report-only`` downgrades every finding to a warning unless the rule is named
by ``--enforce`` (per-rule promotion).

Authority: Runner_Dashboard#5388 (epic #5384, Phase 1.4).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path

import yaml

_ROOT = Path(__file__).resolve().parents[1]
POLICY_PATH = Path("config") / "required_status_checks_policy.json"
DOC_PATH = Path("docs") / "branch-protection.md"
WORKFLOWS_DIR = Path(".github") / "workflows"

BEGIN_MARKER = "<!-- BEGIN GENERATED: gate-status -->"
END_MARKER = "<!-- END GENERATED: gate-status -->"
HEADERS = ("Gate", "Source workflow", "Job", "Kind")

RULE_TABLE = "generated-table-current"
RULE_RESOLVES = "required-context-resolves"
RULE_BLOCKING = "required-context-blocking"
RULES = (RULE_TABLE, RULE_RESOLVES, RULE_BLOCKING)


@dataclass(frozen=True)
class Gate:
    """One check that reports a status on a pull request."""

    context: str
    workflow_file: str
    job_id: str
    report_only: bool


@dataclass(frozen=True)
class Finding:
    rule: str
    message: str


def load_workflows(root: Path) -> dict[str, tuple[str, dict]]:
    """Map each workflow's display name (or file name) to its file name and jobs."""
    directory = root / WORKFLOWS_DIR
    workflows: dict[str, tuple[str, dict]] = {}
    for path in sorted(directory.glob("*.yml")) + sorted(directory.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        jobs = data.get("jobs") or {}
        if isinstance(jobs, dict):
            workflows[data.get("name") or path.name] = (path.name, jobs)
    return workflows


def _job_is_report_only(job: object) -> bool:
    return isinstance(job, dict) and job.get("continue-on-error") is True


def _reported_name(job_id: str, job: object) -> str:
    """The check name a job publishes: its static ``name:`` when it has one."""
    name = job.get("name") if isinstance(job, dict) else None
    if isinstance(name, str) and name and "${{" not in name:
        return name
    return job_id


def resolve_gates(root: Path) -> tuple[list[Gate], list[Finding]]:
    """Join the policy's required contexts to live workflow jobs.

    Returns the resolvable gates plus a finding for every policy context that a
    workflow job does not report (a phantom gate the doc must not call blocking)
    and for every required context whose job is itself report-only.
    """
    policy = json.loads((root / POLICY_PATH).read_text(encoding="utf-8"))
    workflows = load_workflows(root)
    gates: list[Gate] = []
    findings: list[Finding] = []
    for entry in policy.get("required_contexts") or ():
        context, job_id = entry["context"], entry["job_id"]
        resolved = workflows.get(entry["source_workflow"])
        if resolved is None:
            findings.append(
                Finding(RULE_RESOLVES, f"context {context!r}: no workflow named {entry['source_workflow']!r}")
            )
            continue
        filename, jobs = resolved
        job = jobs.get(job_id)
        if job is None:
            findings.append(Finding(RULE_RESOLVES, f"context {context!r}: {filename} has no job {job_id!r}"))
            continue
        if _job_is_report_only(job):
            findings.append(
                Finding(RULE_BLOCKING, f"context {context!r} is required but {filename}:{job_id} is report-only")
            )
        gates.append(Gate(context, filename, job_id, report_only=False))
    advisory = sorted(
        (
            Gate(_reported_name(job_id, job), filename, job_id, report_only=True)
            for filename, jobs in workflows.values()
            for job_id, job in jobs.items()
            if _job_is_report_only(job)
        ),
        key=lambda gate: (gate.workflow_file, gate.job_id),
    )
    return gates + advisory, findings


def _cell(text: str) -> str:
    """A backticked, pipe-escaped Markdown table cell."""
    return "`" + " ".join(text.split()).replace("|", "\\|") + "`"


def render_table(gates: list[Gate]) -> str:
    """Return the Markdown table for ``gates`` (no trailing newline).

    Postcondition: blocking rows first (policy order), then report-only rows
    ordered by (workflow file, job id); cells are padded so Prettier is a no-op.
    """

    def cells(gate: Gate) -> tuple[str, ...]:
        kind = "report-only" if gate.report_only else "blocking"
        return (_cell(gate.context), _cell(gate.workflow_file), _cell(gate.job_id), kind)

    rows = [HEADERS, *(cells(gate) for gate in gates)]
    widths = [max(len(row[index]) for row in rows) for index in range(len(HEADERS))]

    def line(row: tuple[str, ...]) -> str:
        return "| " + " | ".join(cell.ljust(width) for cell, width in zip(row, widths, strict=True)) + " |"

    divider = "| " + " | ".join("-" * width for width in widths) + " |"
    return "\n".join([line(rows[0]), divider, *(line(row) for row in rows[1:])])


def build_table(root: Path) -> str:
    """Render the gate table for ``root`` (the repo checkout or a test fixture)."""
    gates, _ = resolve_gates(root)
    return render_table(gates)


def splice(document: str, table: str) -> str:
    """Return ``document`` with the marked block replaced by ``table``.

    Raises:
        ValueError: when the begin/end markers are missing or out of order.
    """
    start = document.find(BEGIN_MARKER)
    end = document.find(END_MARKER)
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"{BEGIN_MARKER} / {END_MARKER} markers not found in order")
    return f"{document[: start + len(BEGIN_MARKER)]}\n\n{table}\n\n{document[end:]}"


def check_gate_docs(root: Path) -> list[Finding]:
    """Return every gate-doc drift finding for ``root``; empty means clean."""
    _, findings = resolve_gates(root)
    document = (root / DOC_PATH).read_text(encoding="utf-8")
    if BEGIN_MARKER not in document or END_MARKER not in document:
        findings.append(Finding(RULE_TABLE, f"{DOC_PATH.as_posix()} has no {BEGIN_MARKER} block"))
    elif splice(document, build_table(root)) != document:
        findings.append(Finding(RULE_TABLE, f"{DOC_PATH.as_posix()} gate table is stale; run --write"))
    return findings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true", help="rewrite the generated block in place")
    mode.add_argument("--check", action="store_true", help="exit 1 if the block drifted")
    parser.add_argument("--root", type=Path, default=_ROOT, help="repository root (default: this checkout)")
    parser.add_argument("--report-only", action="store_true", help="warn instead of failing")
    parser.add_argument("--enforce", action="append", choices=RULES, default=[], help="promote one rule to fatal")
    args = parser.parse_args(argv)

    if args.write:
        document = (args.root / DOC_PATH).read_text(encoding="utf-8")
        updated = splice(document, build_table(args.root))
        if updated != document:
            (args.root / DOC_PATH).write_text(updated, encoding="utf-8", newline="\n")
        return 0

    findings = check_gate_docs(args.root)
    fatal = [finding for finding in findings if not args.report_only or finding.rule in args.enforce]
    for finding in findings:
        prefix = "::error::" if finding in fatal else "::warning::"
        sys.stderr.write(f"{prefix}{finding.rule}: {finding.message}\n")
    if args.report_only and findings and not fatal:
        sys.stderr.write("gate-status drift check is report-only; no rule is enforced yet\n")
    return 1 if fatal else 0


if __name__ == "__main__":
    raise SystemExit(main())
