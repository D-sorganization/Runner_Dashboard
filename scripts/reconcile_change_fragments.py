#!/usr/bin/env python3
"""Dry-run reconciliation of pending ``changes/`` fragments (#4811).

Gate for moving collation off the per-merge path to a daily/release cadence:
audits every fragment at a git ref against the SPEC.md change log and the
merged-PR stream, with zero data loss (pure read-only git plumbing:
``ls-tree``, ``cat-file --batch``, ``log``, ``show``; nothing is written,
deleted or moved). Each fragment resolves the commit that added it and its
merged PR the way ``collate-changes.yml`` does: the add-commit ``(#N)``
subject first (offline), then the ``commits/<sha>/pulls`` API lookup for
fragments the subject cannot resolve, so a valid merged fragment without a
subject marker is never reported as an orphan. Plus whether a SPEC row
``#<pr>`` already covers it. Orphans (``malformed``, ``pr_unresolved``,
``add_commit_missing``) are the fragments collation could never fold; they
are listed, never touched.

Exit ``0`` zero orphans, ``1`` orphans found, ``2`` unauditable repository.

    python scripts/reconcile_change_fragments.py --repo rd=. --repo gm=../Gasification_Model --ref origin/main
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:  # package context: pytest, ``python -m scripts.reconcile_change_fragments``
    from scripts import changes_fragment_schema as schema
    from scripts import spec_changelog
except ImportError:  # direct script run; a namespace ``scripts`` can poison sys.modules
    import importlib.util
    from types import ModuleType

    def _load_sibling(name: str) -> ModuleType:
        cached = sys.modules.get(name)
        if cached is not None:
            return cached
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
        if spec is None or spec.loader is None:  # pragma: no cover - defensive
            raise
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # frozen dataclasses resolve their module here
        spec.loader.exec_module(module)
        return module

    schema = _load_sibling("changes_fragment_schema")
    spec_changelog = _load_sibling("spec_changelog")

#: Mirrors the collate workflow's grep -oE '\(#[0-9]+\)$' on the add commit.
PR_SUBJECT = re.compile(r"\(#(\d+)\)\s*$")

STATUS_ORDER = ("in_spec", "row_extend", "pending_fold", "pr_unresolved", "add_commit_missing", "malformed")
ORPHAN_STATUSES = frozenset({"pr_unresolved", "add_commit_missing", "malformed"})


class AuditError(RuntimeError):
    """Raised when a repository cannot be audited at all."""


@dataclass(frozen=True)
class FragmentAudit:
    """One classified pending fragment. ``is_orphan`` gates the cadence."""

    name: str
    issue: int | None
    pr: int | None
    status: str
    detail: str = ""

    @property
    def is_orphan(self) -> bool:
        return self.status in ORPHAN_STATUSES


@dataclass
class RepoAudit:
    """Audit result for one repository ref. ``error`` set = repo unfusable."""

    label: str
    root: Path
    ref: str
    audits: list[FragmentAudit] = field(default_factory=list)
    error: str = ""

    @property
    def orphans(self) -> list[FragmentAudit]:
        return [a for a in self.audits if a.is_orphan]

    @property
    def counts(self) -> dict[str, int]:
        return {status: sum(1 for a in self.audits if a.status == status) for status in STATUS_ORDER}


def classify(
    text: str,
    name: str,
    add: tuple[str, str] | None,
    spec_rows: Mapping[str, str],
    pr_resolver: Callable[[str], int | None] | None = None,
) -> FragmentAudit:
    """Classify ``text`` (file ``name``) with its add ``(sha, subject)`` or ``None``.

    ``spec_rows`` maps change-log keys (``#<pr>``) to summary text.
    ``pr_resolver`` is the workflow's ``commits/<sha>/pulls`` fallback, consulted
    only when the subject carries no ``(#N)`` marker.
    """
    fragment, errors = schema.parse(text, Path(name).name)
    if errors:
        return FragmentAudit(name, None, None, "malformed", "; ".join(errors))
    assert fragment is not None
    if add is None:
        return FragmentAudit(name, fragment.issue, None, "add_commit_missing", "no adding commit found at the ref")
    sha, subject = add
    match = PR_SUBJECT.search(subject)
    pr: int | None
    if match is not None:
        pr = int(match.group(1))
    else:
        pr = pr_resolver(sha) if pr_resolver is not None else None
        if pr is None:
            detail = f"subject carries no '(#N)' and no merged PR via commits/<sha>/pulls: {subject!r}"
            return FragmentAudit(name, fragment.issue, None, "pr_unresolved", detail)
    row = spec_rows.get(f"#{pr}")
    if row is None:
        return FragmentAudit(name, fragment.issue, pr, "pending_fold")
    if fragment.summary in row:
        return FragmentAudit(name, fragment.issue, pr, "in_spec")
    detail = f"row #{pr} lacks the fragment summary; replay would append"
    return FragmentAudit(name, fragment.issue, pr, "row_extend", detail)


def _git(root: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and proc.returncode != 0:
        raise AuditError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc


_ORIGIN_SLUG = re.compile(r"[:/]([^/]+)/([^/]+?)(?:\.git)?/?$")


def first_merged_pr(rows: Sequence[Mapping[str, object]]) -> int | None:
    """Mirror the workflow filter ``[.[] | select(.merged_at != null)][0].number``."""
    for row in rows:
        if row.get("merged_at"):
            number = row.get("number")
            return number if isinstance(number, int) else None
    return None


def repo_slug(root: Path) -> str | None:
    """``owner/repo`` of ``origin`` -- the workflow's ``REPO_SLUG``; ``None`` if absent."""
    url = _git(root, "remote", "get-url", "origin", check=False).stdout.strip()
    match = _ORIGIN_SLUG.search(url)
    return f"{match.group(1)}/{match.group(2)}" if match else None


def gh_pr_lookup(root: Path) -> Callable[[str], int | None] | None:
    """Build the ``commits/<sha>/pulls`` resolver the collate workflow runs first.

    Subject-first here (workflow is API-first) keeps a 1,600-fragment audit from
    becoming 1,600 API calls -- fleet network hygiene -- and the two orders agree
    whenever the squash subject carries the marker, so the API is consulted only
    for fragments that would otherwise be reported as ``pr_unresolved`` orphans.
    ``None`` when no origin slug resolves: the audit stays runnable offline.
    """
    slug = repo_slug(root)
    if slug is None:
        return None

    def lookup(sha: str) -> int | None:
        try:
            proc = subprocess.run(
                ["gh", "api", f"repos/{slug}/commits/{sha}/pulls"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                return None
            return first_merged_pr(json.loads(proc.stdout))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    return lookup


def fragment_blobs(root: Path, ref: str, directory: str = schema.CHANGES_DIR) -> dict[str, str]:
    """``{path: text}`` for every fragment-named blob under ``directory`` at ``ref``."""
    listing = _git(root, "ls-tree", "-r", ref, "--", f"{directory}/").stdout
    wanted: dict[str, str] = {}
    for line in listing.splitlines():
        meta, _, path = line.partition("\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == "blob" and schema.is_fragment_path(path):
            wanted[path] = fields[2]
    if not wanted:
        return {}
    blob_out = subprocess.run(
        ["git", "-C", str(root), "cat-file", "--batch"],
        input="\n".join(wanted.values()).encode("utf-8") + b"\n",
        capture_output=True,
        check=True,
    ).stdout
    texts: dict[str, str] = {}
    cursor = 0
    for path, _oid in wanted.items():
        end = blob_out.index(b"\n", cursor)
        header = blob_out[cursor:end].decode("utf-8", "replace").split()
        cursor = end + 1
        if len(header) >= 3 and header[1] == "blob":
            size = int(header[2])
            texts[path] = blob_out[cursor : cursor + size].decode("utf-8", "replace")
            cursor += size + 1
        else:  # pragma: no cover - a listed tree entry cannot be missing
            texts[path] = ""
    return texts


def added_subjects(root: Path, ref: str, directory: str = schema.CHANGES_DIR) -> dict[str, tuple[str, str]]:
    """``{path: (sha, subject)}`` for commits that ADDED fragments, newest first.

    One history walk with the ``--diff-filter=A`` semantics the collate
    workflow runs per fragment; paths visible only in merge diffs fall back
    to that exact per-path command.
    """
    out = _git(
        root, "log", "--diff-filter=A", "--name-only", "--format=%x00%H %x1f%s", ref, "--", f"{directory}/"
    ).stdout
    added: dict[str, tuple[str, str]] = {}
    for record in out.split("\x00"):
        lines = [line for line in record.splitlines() if line.strip()]
        if not lines:
            continue
        sha, _, subject = lines[0].partition(" \x1f")
        for path in lines[1:]:
            added.setdefault(path.strip("/"), (sha, subject))
    return added


def fallback_added_subject(root: Path, ref: str, path: str) -> tuple[str, str] | None:
    sha = _git(root, "log", "-1", "--diff-filter=A", "--format=%H", ref, "--", path).stdout.strip()
    if not sha:
        return None
    subject = _git(root, "show", "-s", "--format=%s", sha).stdout.strip()
    return sha, subject


def spec_rows_at(root: Path, ref: str) -> dict[str, str]:
    """``{key: summary}`` of the SPEC.md change log at ``ref``."""
    proc = _git(root, "show", f"{ref}:SPEC.md", check=False)
    if proc.returncode != 0:
        raise AuditError("SPEC.md not found at the ref; fragments cannot be reconciled against it")
    try:
        changelog = spec_changelog.parse_changelog(proc.stdout)
    except spec_changelog.SpecChangelogError as exc:
        raise AuditError(f"SPEC.md change log is unparsable: {exc}") from exc
    return {row.key: row.summary for row in changelog.rows}


def audit_repo(
    root: Path,
    ref: str = "HEAD",
    label: str = "",
    *,
    pr_resolver: Callable[[str], int | None] | None = None,
) -> RepoAudit:
    """Reconcile every pending fragment of ``root`` at ``ref``. Reads only.

    ``pr_resolver`` overrides the ``commits/<sha>/pulls`` fallback; ``None`` builds
    the gh-backed one and degrades to subject-only when no origin slug resolves.
    """
    audit = RepoAudit(label=label or root.name, root=root, ref=ref)
    if not (root / ".git").exists():
        audit.error = f"{root}: not a git repository"
        return audit
    if _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False).returncode != 0:
        audit.error = f"{root}: ref not found: {ref}"
        return audit
    try:
        rows = spec_rows_at(root, ref)
    except AuditError as exc:
        audit.error = f"{root}: {exc}"
        return audit
    texts = fragment_blobs(root, ref)
    added = added_subjects(root, ref)
    resolver = pr_resolver if pr_resolver is not None else gh_pr_lookup(root)
    for path, text in sorted(texts.items()):
        add = added.get(path) or fallback_added_subject(root, ref, path)
        audit.audits.append(classify(text, path, add, rows, resolver))
    return audit


def _parse_repos(values: Sequence[str]) -> list[tuple[str, Path]]:
    repos: list[tuple[str, Path]] = []
    for value in values:
        name, sep, path = value.partition("=")
        if not sep:
            raise SystemExit(f"--repo wants NAME=PATH, got {value!r}")
        repos.append((name, Path(path)))
    return repos


def main(argv: Sequence[str] | None = None) -> int:
    """Run the dry-run audit. Exit 0 = zero orphans, 1 = orphans, 2 = unusable repo."""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")
    parser = argparse.ArgumentParser(description="Dry-run reconciliation of pending changes/ fragments (read-only).")
    parser.add_argument("--repo", action="append", default=[], metavar="NAME=PATH", help="repeatable label=PATH")
    parser.add_argument("--ref", default="HEAD", help="git ref to audit (default HEAD)")
    parser.add_argument("--json", action="store_true", help="emit the machine-readable report instead of text")
    parser.add_argument("--max-list", type=int, default=50, help="cap on printed orphan lines per repo")
    args = parser.parse_args(argv)
    if not args.repo:
        parser.error("--repo NAME=PATH is required; auditing zero repositories is not a pass")

    audits = [audit_repo(root, args.ref, label) for label, root in _parse_repos(args.repo)]
    failed = [a for a in audits if a.error]
    orphan_total = sum(len(a.orphans) for a in audits)
    payload = {
        "dry_run": True,
        "ref": args.ref,
        "repos": [
            {
                "label": a.label,
                "root": str(a.root),
                "total": len(a.audits),
                "counts": a.counts,
                "error": a.error,
                "orphans": [asdict(o) for o in a.orphans],
            }
            for a in audits
        ],
        "orphan_total": orphan_total,
        "pass": orphan_total == 0 and not failed,
    }
    if args.json:
        print(json.dumps(payload))
    else:
        print("dry-run fragment reconciliation - nothing is written, deleted or moved")
        for a in audits:
            if a.error:
                print(f"repo {a.label}: FATAL: {a.error}")
                continue
            counts = ", ".join(f"{status}={n}" for status, n in a.counts.items() if n)
            print(f"repo {a.label} [{a.ref}]: total={len(a.audits)} {counts} orphans={len(a.orphans)}")
            for orphan in a.orphans[: args.max_list]:
                print(f"  ORPHAN {orphan.name}: {orphan.status} - {orphan.detail}")
            if len(a.orphans) > args.max_list:
                print(f"  ... {len(a.orphans) - args.max_list} more orphans (--max-list)")
        verdict = "NOT satisfied - collation must stay on the merge path" if orphan_total or failed else "satisfied"
        print(f"RESULT: {orphan_total} orphan(s) across {len(audits)} repo(s); cadence gate {verdict}")

    if failed:
        return 2
    return 1 if orphan_total else 0


if __name__ == "__main__":
    sys.exit(main())
