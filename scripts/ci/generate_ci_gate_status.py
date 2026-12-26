#!/usr/bin/env python3
"""Generate and drift-check ``docs/ci-gate-status.md`` from workflow/ruleset config (#5388)."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
POLICY_REL = Path("config/required_status_checks_policy.json")
SUPPLEMENT_REL = Path("config/repository_rulesets/required-status-checks-supplement.json")
ENFORCED_SNAPSHOT_REL = Path("config/ci_gate_enforced_snapshot.json")
RULES_CONFIG_REL = Path("config/ci_gate_rules.json")
WORKFLOWS_REL, OUTPUT_REL = Path(".github/workflows"), Path("docs/ci-gate-status.md")
RULE_NAME, ENV_MODE_VAR = "ci_gate_status_drift", "CI_GATE_STATUS_DRIFT_MODE"
VALID_MODES: tuple[str, ...] = ("report-only", "blocking")
PR_EVENTS: tuple[str, ...] = ("pull_request", "pull_request_target", "merge_group")
BEGIN_MARKER = "<!-- BEGIN GENERATED: ci-gate-status -->"
END_MARKER = "<!-- END GENERATED: ci-gate-status -->"
DOC_HEADER = (
    "# CI Gate Status\n\n"
    "Generated from `.github/workflows/*.yml`, `config/required_status_checks_policy.json`, "
    "`config/ci_gate_enforced_snapshot.json` (committed snapshot of live enforcement), "
    "and `config/ci_gate_rules.json`.\n\n"
    "Regenerate with: `python scripts/ci/generate_ci_gate_status.py --write`\n\n"
)


@dataclass(frozen=True)
class DriftResult:
    drifted: bool
    mode: str
    diff: str


def validate_mode(mode: object) -> str:
    """Validate a rule enforcement mode (Design by Contract: fail closed)."""
    if not isinstance(mode, str):
        raise TypeError(f"mode must be a str, got {type(mode).__name__}")
    if mode not in VALID_MODES:
        raise ValueError(f"invalid mode {mode!r}; expected one of {VALID_MODES}")
    return mode


def _load_json_dict(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object in {path}")
    return data


def _load_rules_map(path: Path) -> dict[str, tuple[str, int | None, str]]:
    if not path.is_file():
        return {}
    data = _load_json_dict(path)
    ver, rules = data.get("schema_version"), data.get("rules")
    if isinstance(ver, bool) or ver != 1 or not isinstance(rules, dict):
        raise ValueError(f"invalid rules config schema in {path}")
    parsed: dict[str, tuple[str, int | None, str]] = {}
    for rid in sorted(rules):
        entry = rules[rid]
        if not isinstance(entry, dict):
            raise ValueError(f"rule {rid!r} must be a mapping")
        issue = entry.get("issue")
        if issue is not None and (isinstance(issue, bool) or not isinstance(issue, int) or issue < 1):
            raise ValueError(f"rule {rid!r} issue must be a positive int, got {issue!r}")
        parsed[rid] = (validate_mode(entry.get("mode")), issue, str(entry.get("description") or "").strip())
    return parsed


def _load_enforced_snapshot(path: Path) -> dict[str, str]:
    """Load committed snapshot of live enforcement: context -> source label.

    The policy file states intent; only contexts listed here are reported as
    blocking. Missing snapshot means nothing is claimed enforced (fail closed
    towards 'intended-not-enforced', never false 'blocking').
    """
    if not path.is_file():
        return {}
    data = _load_json_dict(path)
    ver, enforced = data.get("schema_version"), data.get("enforced")
    if isinstance(ver, bool) or ver != 1 or not isinstance(enforced, dict):
        raise ValueError(f"invalid enforced snapshot schema in {path}")
    parsed: dict[str, str] = {}
    for ctx in sorted(enforced):
        source = enforced[ctx]
        if not isinstance(ctx, str) or not ctx.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError(f"enforced snapshot entry {ctx!r} must map context -> non-empty source string")
        parsed[ctx] = source.strip()
    return parsed


def resolve_rule_mode(
    rules_config_path: Path, *, rule_id: str = RULE_NAME, cli_mode: str | None = None, env_mode: str | None = None
) -> str:
    """Resolve enforcement mode with precedence: CLI > env > config file."""
    if not isinstance(rule_id, str) or not rule_id.strip():
        raise ValueError("rule_id must be a non-empty string")
    rules = _load_rules_map(rules_config_path)
    if rule_id not in rules:
        raise ValueError(f"rule {rule_id!r} not found in {rules_config_path}")
    if cli_mode is not None:
        return validate_mode(cli_mode)
    env_val = os.environ.get(f"{rule_id.upper()}_MODE") if env_mode is None else env_mode
    return validate_mode(env_val) if env_val else rules[rule_id][0]


def _render_table(headers: Sequence[str], rows: Iterable[Sequence[str]]) -> str:
    clean = [tuple(headers), *(tuple(" ".join(c.split()).replace("|", "\\|") for c in r) for r in rows)]
    widths = [max(len(r[i]) for r in clean) for i in range(len(headers))]

    def fmt(cells: Sequence[str]) -> str:
        return "| " + " | ".join(c.ljust(w) for c, w in zip(cells, widths, strict=True)) + " |"

    return "\n".join([fmt(clean[0]), "| " + " | ".join("-" * w for w in widths) + " |", *(fmt(r) for r in clean[1:])])


def render_generated_block(repo_root: Path, *, rules_config_path: Path | None = None) -> str:
    """Load workflow/ruleset/policy config and render the deterministic Markdown block."""
    if not isinstance(repo_root, Path) or not repo_root.is_dir():
        raise ValueError(f"repo_root must be an existing directory: {repo_root}")
    policy = _load_json_dict(repo_root / POLICY_REL)
    branch, up_to_date = policy.get("branch"), policy.get("require_branches_up_to_date")
    if not isinstance(branch, str) or not branch or not isinstance(up_to_date, bool):
        raise ValueError("policy must define non-empty str 'branch' and bool 'require_branches_up_to_date'")
    wf_dir = repo_root / WORKFLOWS_REL
    if not wf_dir.is_dir():
        raise FileNotFoundError(f"workflows directory missing: {wf_dir}")
    by_name: dict[str, tuple[str, dict[Any, Any], tuple[str, ...]]] = {}
    all_wfs: list[tuple[str, str, tuple[str, ...]]] = []
    for path in sorted(wf_dir.glob("*.yml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if isinstance(doc, dict):
            raw = doc.get("on") if "on" in doc else doc.get(True)
            trigs = (
                (raw,) if isinstance(raw, str) else tuple(str(k) for k in raw) if isinstance(raw, (list, dict)) else ()
            )
            name, rel = str(doc.get("name") or path.stem), f".github/workflows/{path.name}"
            by_name[name] = (rel, doc, trigs)
            all_wfs.append((name, rel, trigs))

    entries = policy.get("required_contexts")
    if not isinstance(entries, list) or not entries:
        raise ValueError("policy.required_contexts must be a non-empty list")
    enforced = _load_enforced_snapshot(repo_root / ENFORCED_SNAPSHOT_REL)
    req_files: set[str] = set()
    blocking: list[tuple[str, tuple[str, ...]]] = []
    intended: list[tuple[str, tuple[str, ...]]] = []
    policy_contexts: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("each required_contexts entry must be a mapping")
        ctx, wf_name, jid = (str(entry.get(k) or "") for k in ("context", "source_workflow", "job_id"))
        if not (ctx and wf_name and jid) or wf_name not in by_name:
            raise ValueError(f"invalid required_contexts entry or missing workflow: {entry!r}")
        rel, doc, trigs = by_name[wf_name]
        if jid not in (doc.get("jobs") or {}):
            raise ValueError(f"required context {ctx!r} references missing job {jid!r} in {rel}")
        policy_contexts.add(ctx)
        evs = ", ".join(f"`{e}`" for e in PR_EVENTS if e in trigs) or "-"
        if ctx in enforced:
            row = (f"`{ctx}`", f"`{wf_name}` (`{rel}`)", f"`{jid}`", evs, "blocking", enforced[ctx])
            blocking.append((f"{ctx.lower()}:{jid}", row))
        else:
            row = (
                f"`{ctx}`",
                f"`{wf_name}` (`{rel}`)",
                f"`{jid}`",
                evs,
                "intended-not-enforced",
                "not in enforced snapshot",
            )
            intended.append((f"{ctx.lower()}:{jid}", row))
        req_files.add(rel)
    unknown_enforced = sorted(set(enforced) - policy_contexts)
    if unknown_enforced:
        raise ValueError(f"enforced snapshot lists contexts not in policy: {unknown_enforced!r}")

    b_rows = [r for _, r in sorted(blocking, key=lambda p: p[0])]
    i_rows = [r for _, r in sorted(intended, key=lambda p: p[0])]
    note = "not in required_status_checks_policy.json"
    nb_rows = [
        (f"`{n}`", f"`{rel}`", ", ".join(f"`{e}`" for e in PR_EVENTS if e in t), "report-only", note)
        for n, rel, t in sorted(all_wfs, key=lambda x: x[1].lower())
        if rel not in req_files and any(e in t for e in PR_EVENTS)
    ]
    r_rows = [
        (f"`{k}`", f"`{m}`", f"#{i}" if i else "-", d or "-")
        for k, (m, i, d) in _load_rules_map(rules_config_path or (repo_root / RULES_CONFIG_REL)).items()
    ]
    mq = policy.get("merge_queue") or {}
    mq_p = mq.get("parameters") or {}
    mq_req = str(bool(mq.get("required", False))).lower()
    mq_meta = f"`{mq_p.get('merge_method') or 'SQUASH'}`, grouping `{mq_p.get('grouping_strategy') or 'ALLGREEN'}`"
    b_hdrs = ("Check Context", "Workflow", "Job ID", "PR / Queue Events", "Status", "Source")
    parts = [
        f"## Merge Policy Summary (`{branch}`)\n",
        f"- **Merge queue required:** `{mq_req}` ({mq_meta})",
        f"- **Require branches up to date before merging:** `{str(up_to_date).lower()}`",
        f"- **Blocking required checks:** `{len(b_rows)}`",
        f"- **Intended but not currently enforced:** `{len(i_rows)}`",
        f"- **Non-blocking / report-only PR workflows:** `{len(nb_rows)}`",
        "\n## Blocking Required Status Checks\n",
        _render_table(b_hdrs, b_rows),
    ]
    if i_rows:
        parts.append("\n## Intended Required Checks (Not Currently Enforced)\n")
        parts.append(_render_table(b_hdrs, i_rows))
    if nb_rows:
        parts.append("\n## Non-Blocking / Report-Only PR Workflows\n")
        parts.append(_render_table(("Workflow", "File", "PR / Queue Events", "Status", "Notes"), nb_rows))
    if r_rows:
        parts.append("\n## Configurable Guardrail Rules (`config/ci_gate_rules.json`)\n")
        parts.append(_render_table(("Rule ID", "Mode", "Tracking Issue", "Description"), r_rows))
    return "\n".join(parts)


def splice_document(existing: str, generated_block: str) -> str:
    """Replace the generated block in ``existing``, or wrap with standard header when empty."""
    if not existing.strip():
        return f"{DOC_HEADER}{BEGIN_MARKER}\n\n{generated_block}\n\n{END_MARKER}\n"
    start, end = existing.find(BEGIN_MARKER), existing.find(END_MARKER)
    if start == -1 or end == -1 or end < start:
        raise ValueError(f"{BEGIN_MARKER} / {END_MARKER} markers not found in order")
    tail = existing[end:] if existing.endswith("\n") else f"{existing[end:]}\n"
    return f"{existing[: start + len(BEGIN_MARKER)]}\n\n{generated_block}\n\n{tail}"


def check_drift(
    repo_root: Path,
    *,
    output_path: Path | None = None,
    rules_config_path: Path | None = None,
    cli_mode: str | None = None,
) -> DriftResult:
    """Compare the current gate-status document against freshly rendered content."""
    target, rules_path = output_path or (repo_root / OUTPUT_REL), rules_config_path or (repo_root / RULES_CONFIG_REL)
    mode = resolve_rule_mode(rules_path, cli_mode=cli_mode)
    actual = target.read_text(encoding="utf-8") if target.is_file() else ""
    expected = splice_document(actual, render_generated_block(repo_root, rules_config_path=rules_path))
    diff = "".join(difflib.unified_diff(actual.splitlines(True), expected.splitlines(True), "actual", "expected"))
    return DriftResult(drifted=actual != expected, mode=mode, diff=diff)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    act = parser.add_mutually_exclusive_group(required=True)
    act.add_argument("--write", action="store_true")
    act.add_argument("--check", action="store_true")
    for flag, default in (("--repo-root", REPO_ROOT), ("--output", None), ("--rules-config", None)):
        parser.add_argument(flag, type=Path, default=default)
    parser.add_argument("--mode", choices=VALID_MODES, default=None)
    args = parser.parse_args(argv)
    out, rules = args.output or (args.repo_root / OUTPUT_REL), args.rules_config or (args.repo_root / RULES_CONFIG_REL)
    if args.write:
        existing = out.read_text(encoding="utf-8") if out.is_file() else ""
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            splice_document(existing, render_generated_block(args.repo_root, rules_config_path=rules)),
            encoding="utf-8",
            newline="\n",
        )
        print(f"ci-gate-status: wrote {out}")
        return 0
    res = check_drift(args.repo_root, output_path=out, rules_config_path=rules, cli_mode=args.mode)
    if not res.drifted:
        print(f"ci-gate-status: clean (mode={res.mode})")
        return 0
    prefix = "::error::" if res.mode == "blocking" else "::warning::"
    print(f"{prefix}ci-gate-status drift detected (mode={res.mode}); run --write\n{res.diff}", file=sys.stderr)
    return 1 if res.mode == "blocking" else 0


if __name__ == "__main__":
    raise SystemExit(main())
