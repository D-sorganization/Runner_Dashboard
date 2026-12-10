"""Read fleet PRs from GitHub and compute ``opened_while_over_cap`` by opening identity (#5068, O5 flag 2).

``python -m coordination.wip_gate_report --owner D-sorganization --since 2026-12-09T00:00:00Z``
Read-only: prints the metric and the open PRs the repo backstop would hold.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from coordination.wip_gate import PrRecord, opened_while_over_cap, parse_time, plan_backstop_holds

Runner = Callable[..., subprocess.CompletedProcess[str]]
_QUERY = """query($q: String!, $endCursor: String) {
  search(query: $q, type: ISSUE, first: 100, after: $endCursor) {
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { number createdAt closedAt isDraft
      repository { nameWithOwner } author { login } labels(first: 30) { nodes { name } }
      timelineItems(itemTypes: [READY_FOR_REVIEW_EVENT], last: 1) {
        nodes { ... on ReadyForReviewEvent { createdAt actor { login } } } }
    } }
  }
}"""


def gh_stdout(cmd: list[str], *, run: Runner = subprocess.run, env: Mapping[str, str] | None = None) -> str:
    """Run ``gh``; raise ``CalledProcessError`` on a non-zero exit so callers can fail closed."""
    done = run(cmd, capture_output=True, text=True, timeout=120, check=False, env=dict(env) if env else None)
    if done.returncode != 0:
        raise subprocess.CalledProcessError(done.returncode, cmd[:3], output=done.stdout, stderr=done.stderr)
    return done.stdout


def search_prs(
    query: str, *, gh: str = "gh", run: Runner = subprocess.run, env: Mapping[str, str] | None = None
) -> list[PrRecord]:
    """Every PR the GitHub search ``query`` matches, across all pages. Raises on any read failure."""
    cmd = [gh, "api", "graphql", "--paginate", "-f", f"query={_QUERY}", "-F", f"q={query}"]
    out = gh_stdout([*cmd, "--jq", ".data.search.nodes[]"], run=run, env=env)
    return [record_from_node(json.loads(line)) for line in out.splitlines() if line.strip()]


def record_from_node(node: dict[str, Any]) -> PrRecord:
    """Active from the last ready_for_review event, else from creation; never while still a draft."""
    created = parse_time(node["createdAt"])
    events = (node.get("timelineItems") or {}).get("nodes") or []
    event: dict[str, Any] = events[-1] if events else {}
    activated = None if node.get("isDraft") else (parse_time(event["createdAt"]) if event else created)
    return PrRecord(
        repo=node["repository"]["nameWithOwner"],
        number=int(node["number"]),
        author=str((node.get("author") or {}).get("login") or ""),
        created_at=created,
        activated_at=activated,
        closed_at=parse_time(node["closedAt"]) if node.get("closedAt") else None,
        labels=frozenset(lab["name"] for lab in (node.get("labels") or {}).get("nodes") or []),
        promoted_by=str((event.get("actor") or {}).get("login") or ""),
    )


def build_report(owner: str, since: datetime) -> dict[str, object]:
    """Open PRs plus everything updated since ``since``, so PRs closed inside the window still count."""
    stamp = since.strftime("%Y-%m-%dT%H:%M:%SZ")
    queries = (f"org:{owner} is:pr is:open", f"org:{owner} is:pr updated:>={stamp}")
    records = list({(r.repo, r.number): r for q in queries for r in search_prs(q)}.values())
    report = opened_while_over_cap(records, since=since)
    return {
        "opened_while_over_cap": report.total,
        "by_identity": report.by_identity,
        "rows": [
            {"pr": f"{pr.repo}#{pr.number}", "identity": pr.identity, "promoted_by": pr.promoted_by, "reason": why}
            for pr, why in report.rows
        ],
        "backstop_holds": [f"{r.repo}#{r.number}" for r in plan_backstop_holds(records)],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitHub-computed opened_while_over_cap (#5068)")
    parser.add_argument("--owner", required=True)
    parser.add_argument("--since", required=True, type=parse_time)
    args = parser.parse_args(argv)
    json.dump(build_report(args.owner, args.since), sys.stdout, indent=2)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
