#!/usr/bin/env python3
"""Weekly safe remote-branch pruner for the six core repos (issue 4927).

Dry-run unless ``--apply`` is set. Repos outside that allowlist are excluded.
A delete is allowed only when the branch is not protected, not an open
pull-request head or base, and not in a known live-ref list, and it is either
already merged or its last commit is older than 14 days. When the live-ref
list is missing, stale branches are kept.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

CORE_REPOS = (
    "UpstreamDrift",
    "Tools",
    "Runner_Dashboard",
    "Repository_Management",
    "Gasification_Model",
    "AffineDrift",
)
STALE_DAYS = 14
_PROTECTED_EXACT = frozenset({"main", "master", "gh-pages"})
_PROTECTED_PREFIXES = ("release/", "releases/")
_PROTECTED_MARKERS = ("pr-10507", "pr-10633")
_DELETE_REASONS = frozenset({"merged", "stale_unreferenced"})

Deleter = Callable[[str, str], None]


def repo_excluded(repo: str) -> bool:
    """Return True when the repo is outside the core allowlist and must be kept."""
    return repo not in CORE_REPOS


def _now(value: str | None) -> datetime:
    if value:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    return datetime.now(UTC)


def _committed(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed


def protected_reason(name: str, default_branch: str) -> str | None:
    """Return ``protected`` when the name must never be deleted."""
    if name == default_branch or name in _PROTECTED_EXACT:
        return "protected"
    if name.startswith(_PROTECTED_PREFIXES):
        return "protected"
    if any(marker in name for marker in _PROTECTED_MARKERS):
        return "protected"
    return None


def _decision(repo: str, name: str, sha: str, action: str, reason: str) -> dict[str, str]:
    return {"repo": repo, "name": name, "sha": sha, "action": action, "reason": reason}


def classify_repo(repo: str, payload: dict, *, now: datetime, stale_days: int) -> list[dict[str, str]]:
    """Classify one repo snapshot. Unknown live refs block stale deletes."""
    if repo_excluded(repo):
        return [
            _decision(repo, branch.get("name", ""), branch.get("sha", ""), "keep", "excluded")
            for branch in payload.get("branches", [])
        ]
    default_branch = str(payload.get("default_branch") or "main")
    open_refs = set(payload.get("open_refs") or [])
    live_refs = payload.get("live_refs")
    live_known = live_refs is not None
    live_set = set(live_refs or [])
    cutoff = now - timedelta(days=stale_days)
    decisions: list[dict[str, str]] = []
    for branch in payload.get("branches", []):
        name = str(branch["name"])
        sha = str(branch.get("sha") or "")
        reason = protected_reason(name, default_branch)
        action = "keep"
        if reason is None and name in open_refs:
            reason = "open_pr"
        elif reason is None and name in live_set:
            reason = "live_ref"
        elif reason is None and not live_known:
            reason = "live_refs_unknown"
        elif reason is None and branch.get("merged"):
            action, reason = "delete", "merged"
        elif reason is None and branch.get("committed_at"):
            if _committed(str(branch["committed_at"])) < cutoff:
                action, reason = "delete", "stale_unreferenced"
            else:
                reason = "young"
        elif reason is None:
            reason = "undated"
        if action == "delete" and reason not in _DELETE_REASONS:
            raise ValueError(f"refusing unsafe delete {repo}:{name} ({reason})")
        decisions.append(_decision(repo, name, sha, action, reason or "undated"))
    return decisions


def plan_prune(snapshot: dict, *, now: datetime, dry_run: bool, stale_days: int = STALE_DAYS) -> dict:
    """Plan deletes. Raises when a planned delete breaks a safety rule."""
    decisions: list[dict[str, str]] = []
    for repo, payload in snapshot.get("repos", {}).items():
        decisions.extend(classify_repo(str(repo), payload, now=now, stale_days=stale_days))
    for item in decisions:
        if item["action"] != "delete":
            continue
        if repo_excluded(item["repo"]) or item["reason"] not in _DELETE_REASONS:
            raise ValueError(f"unsafe plan: {item}")
    return {
        "dry_run": dry_run,
        "decisions": decisions,
        "delete_count": sum(1 for item in decisions if item["action"] == "delete"),
    }


def apply_plan(plan: dict, deleter: Deleter) -> dict:
    """Delete planned branches only when the plan is not a dry-run."""
    deleted: list[dict[str, str]] = []
    failures: list[dict[str, str]] = []
    if not plan["dry_run"]:
        for item in plan["decisions"]:
            if item["action"] != "delete":
                continue
            try:
                deleter(item["repo"], item["name"])
            except Exception as exc:  # noqa: BLE001 - one branch must not abort the audit
                failures.append({"repo": item["repo"], "name": item["name"], "error": str(exc)})
                continue
            deleted.append({"repo": item["repo"], "name": item["name"]})
    return {
        "dry_run": bool(plan["dry_run"]),
        "decisions": plan["decisions"],
        "deleted": deleted,
        "failures": failures,
    }


def write_audit(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _request(method: str, url: str, token: str, payload: dict | None = None) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "safe-remote-branch-prune")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=60) as response:  # noqa: S310 - GitHub API only
        body = response.read().decode("utf-8")
    return json.loads(body) if body else {}


_REFS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    defaultBranchRef { name }
    refs(refPrefix: "refs/heads/", first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { name target { oid ... on Commit { committedDate } } }
    }
  }
}
"""

_PRS_QUERY = """
query($owner: String!, $name: String!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { headRefName baseRefName }
    }
  }
}
"""


def _graphql(token: str, query: str, variables: dict) -> dict:
    payload = _request("POST", "https://api.github.com/graphql", token, {"query": query, "variables": variables})
    if payload.get("errors"):
        raise RuntimeError(json.dumps(payload["errors"])[:400])
    return payload.get("data") or {}


def fetch_snapshot(owner: str, repos: list[str], token: str, live_refs: dict | None) -> dict:
    """Read branch dates and open pull requests. Does not delete."""
    snapshot: dict[str, dict] = {}
    for repo in repos:
        if repo_excluded(repo):
            continue
        branches: list[dict] = []
        default_branch = "main"
        cursor: str | None = None
        for _page in range(40):
            data = _graphql(token, _REFS_QUERY, {"owner": owner, "name": repo, "cursor": cursor})
            repository = data.get("repository") or {}
            if repository.get("defaultBranchRef"):
                default_branch = repository["defaultBranchRef"]["name"]
            refs = (repository.get("refs") or {})
            for node in refs.get("nodes") or []:
                target = node.get("target") or {}
                branches.append(
                    {
                        "name": node.get("name") or "",
                        "sha": target.get("oid") or "",
                        "committed_at": target.get("committedDate") or "",
                        "merged": False,
                    }
                )
            page = refs.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        open_refs: set[str] = set()
        cursor = None
        for _page in range(20):
            data = _graphql(token, _PRS_QUERY, {"owner": owner, "name": repo, "cursor": cursor})
            pulls = ((data.get("repository") or {}).get("pullRequests") or {})
            for node in pulls.get("nodes") or []:
                if node.get("headRefName"):
                    open_refs.add(node["headRefName"])
                if node.get("baseRefName"):
                    open_refs.add(node["baseRefName"])
            page = pulls.get("pageInfo") or {}
            if not page.get("hasNextPage"):
                break
            cursor = page.get("endCursor")
        repo_live = None if live_refs is None else list(live_refs.get(repo, []))
        snapshot[repo] = {
            "default_branch": default_branch,
            "open_refs": sorted(open_refs),
            "live_refs": repo_live,
            "branches": branches,
        }
    return {"repos": snapshot}


def delete_branch(owner: str, repo: str, name: str, token: str) -> None:
    """Delete one remote branch. Caller must already have classified it."""
    if repo_excluded(repo) or protected_reason(name, "main"):
        raise ValueError(f"refusing delete {repo}:{name}")
    quoted = urllib.parse.quote(name, safe="")
    url = f"https://api.github.com/repos/{owner}/{repo}/git/refs/heads/{quoted}"
    try:
        _request("DELETE", url, token)
    except urllib.error.HTTPError as exc:
        if exc.code != 204 and exc.code != 404:
            raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Plan or apply a safe remote branch prune.")
    parser.add_argument("--fixture")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--audit", required=True)
    parser.add_argument("--owner", default="D-sorganization")
    parser.add_argument("--repos", nargs="*", default=list(CORE_REPOS))
    parser.add_argument("--live-refs")
    parser.add_argument("--assume-no-live-refs", action="store_true")
    parser.add_argument("--now")
    args = parser.parse_args(argv)
    repos = [repo for repo in args.repos if not repo_excluded(repo)]
    now = _now(args.now)
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    audit_path = Path(args.audit)
    if args.apply and not args.live_refs:
        sys.stderr.write("apply refused: a live ref file is required\n")
        return 2
    if args.fixture:
        snapshot = json.loads(Path(args.fixture).read_text(encoding="utf-8"))
    elif not token:
        write_audit(
            audit_path,
            {"decisions": [], "deleted": [], "dry_run": True, "failures": [], "status": "skipped_missing_credentials"},
        )
        return 0
    else:
        live: dict | None = None
        if args.live_refs:
            live = json.loads(Path(args.live_refs).read_text(encoding="utf-8"))
        elif args.assume_no_live_refs:
            live = {repo: [] for repo in repos}
        snapshot = fetch_snapshot(args.owner, repos, token, live)
    plan = plan_prune(snapshot, now=now, dry_run=not args.apply)
    report = apply_plan(plan, (lambda repo, name: delete_branch(args.owner, repo, name, token)))
    write_audit(audit_path, report)
    sys.stdout.write(f"dry_run={report['dry_run']} deleted={len(report['deleted'])} planned={plan['delete_count']}\n")
    return 0 if not report["failures"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
