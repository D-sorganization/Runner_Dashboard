"""Base-commit suppression freeze for ``# noqa`` / ``# type: ignore`` (#5386).

Compares a PR head against its merge-base per file and directive, following
git renames (``-M``). A violation is any file that increases its suppression
count or widens a scoped ignore to a blanket one
(``# type: ignore[arg-type]`` -> ``# type: ignore``, ``# noqa: F401`` ->
``# noqa``).

Report-only by default for the 2-week burn-in: violations are printed but the
exit code stays 0 unless ``--strict`` is given. Per-rule toggles
(``--disable-noqa`` / ``--disable-type-ignore``) exist for the burn-in.
"""

from __future__ import annotations

import argparse
import io
import logging
import os
import re
import subprocess
import sys
import tokenize
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("suppression_freeze")

# Plain noqa plus the file-level ruff/flake8 forms (optionally scoped to
# codes); Ruff honors uppercase NOQA as well.
_NOQA_RE = re.compile(r"#\s*(?:ruff:\s*|flake8:\s*)?noqa\b(?:\s*:\s*([A-Za-z0-9,_\-\s]+))?", re.IGNORECASE)
_TYPE_IGNORE_RE = re.compile(r"#\s*type:\s*ignore(?:\[([^\]]*)\])?")


@dataclass(frozen=True)
class Violation:
    path: str
    rule: str
    detail: str


@dataclass(frozen=True)
class FreezeConfig:
    report_only: bool = True
    noqa_enabled: bool = True
    type_ignore_enabled: bool = True


def _comment_texts(text: str) -> list[str]:
    """Return only real COMMENT token texts, so suppression-looking text
    inside string literals and docstrings never counts. Untokenizable
    fragments fall back to the raw text (the previous behavior)."""
    try:
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        return [tok.string for tok in tokens if tok.type == tokenize.COMMENT]
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return [text]


def _counts(text: str, pattern: re.Pattern[str]) -> tuple[int, int]:
    """Return (total, blanket) suppression counts for one directive pattern,
    counting only real comment tokens."""
    total = 0
    blanket = 0
    for comment in _comment_texts(text):
        for match in pattern.finditer(comment):
            total += 1
            codes = match.group(1)
            if codes is None or not codes.strip():
                blanket += 1
    return total, blanket


def find_violations(
    base: dict[str, str],
    head: dict[str, str],
    renames: dict[str, str] | None = None,
    config: FreezeConfig | None = None,
) -> list[Violation]:
    """Compare per-file suppression counts between base and head contents.

    ``renames`` maps a head path to its base path. Files only in head are
    compared against empty base content; files only in base (deletions,
    rename sources) are not violations.
    """
    cfg = config or FreezeConfig()
    renames = renames or {}
    violations: list[Violation] = []
    rules: list[tuple[str, re.Pattern[str]]] = []
    if cfg.noqa_enabled:
        rules.append(("noqa", _NOQA_RE))
    if cfg.type_ignore_enabled:
        rules.append(("type-ignore", _TYPE_IGNORE_RE))
    for path in sorted(head):
        base_path = renames.get(path, path)
        base_text = base.get(base_path, "")
        head_text = head[path]
        for name, pattern in rules:
            base_total, base_blanket = _counts(base_text, pattern)
            head_total, head_blanket = _counts(head_text, pattern)
            if head_total > base_total:
                violations.append(
                    Violation(
                        path,
                        f"{name}-count-increase",
                        f"{name} count {base_total} -> {head_total}",
                    )
                )
            elif head_blanket > base_blanket:
                violations.append(
                    Violation(
                        path,
                        f"{name}-blanket-widening",
                        f"blanket {name} count {base_blanket} -> {head_blanket}",
                    )
                )
    return violations


def _git_show(repo: Path, ref: str, path: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show", f"{ref}:{path}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def collect_git_maps(base_sha: str, head_sha: str, repo: Path) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """Collect base/head file contents for changed .py files, following renames.

    ``-z`` keeps non-ASCII paths literal (no core.quotePath quoting); fields
    are NUL-separated, and a rename/copy record carries both paths.
    """
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-status", "-z", "-M", base_sha, head_sha],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        check=True,
    )
    base_map: dict[str, str] = {}
    head_map: dict[str, str] = {}
    renames: dict[str, str] = {}
    fields = [field for field in proc.stdout.split("\0") if field]
    index = 0
    while index < len(fields):
        entry = fields[index]
        index += 1
        # With -z the status is its own field (``R100``, ``A``, ...); without
        # a tab the following field(s) are the path(s).
        if "\t" in entry:
            status, first_path = entry.split("\t", 1)
            paths_ahead = [] if status.startswith(("R", "C")) else [first_path]
            if status.startswith(("R", "C")):
                if index >= len(fields):
                    break
                paths_ahead = [first_path, fields[index]]
                index += 1
        elif entry[0].isalpha() and (len(entry) == 1 or entry[1:].isdigit()):
            status = entry
            if status.startswith(("R", "C")):
                if index + 1 >= len(fields):
                    break
                paths_ahead = [fields[index], fields[index + 1]]
                index += 2
            elif index < len(fields):
                paths_ahead = [fields[index]]
                index += 1
            else:
                break
        else:
            continue
        if status.startswith(("R", "C")) and len(paths_ahead) == 2:
            old_path, new_path = paths_ahead
            if status.startswith("R"):
                renames[new_path] = old_path
            if new_path.endswith(".py"):
                base_map[old_path] = _git_show(repo, base_sha, old_path)
                head_map[new_path] = _git_show(repo, head_sha, new_path)
        elif status in {"A", "M"} and len(paths_ahead) == 1 and paths_ahead[0].endswith(".py"):
            path = paths_ahead[0]
            if status == "M":
                base_map[path] = _git_show(repo, base_sha, path)
            head_map[path] = _git_show(repo, head_sha, path)
    return base_map, head_map, renames


def _merge_base(repo: Path, head_sha: str, base_ref: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), "merge-base", base_ref, head_sha],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def main(
    argv: list[str] | None = None,
    base: dict[str, str] | None = None,
    head: dict[str, str] | None = None,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default="origin/main", help="Base ref for merge-base")
    parser.add_argument("--head", default="HEAD", help="Head ref to compare")
    parser.add_argument("--repo", default=".", help="Repository path")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--strict", action="store_true", help="Exit 1 on violations")
    mode.add_argument("--report-only", action="store_true", help="Report only (default)")
    parser.add_argument("--disable-noqa", action="store_true")
    parser.add_argument("--disable-type-ignore", action="store_true")
    args = parser.parse_args(argv)

    env_report_only = os.environ.get("SUPPRESSION_FREEZE_REPORT_ONLY", "1") != "0"
    report_only = env_report_only if not args.strict else False
    if args.report_only:
        report_only = True
    config = FreezeConfig(
        report_only=report_only,
        noqa_enabled=not args.disable_noqa,
        type_ignore_enabled=not args.disable_type_ignore,
    )

    if base is None or head is None:
        repo = Path(args.repo)
        base_sha = _merge_base(repo, args.head, args.base)
        base_map, head_map, renames = collect_git_maps(base_sha, args.head, repo)
    else:
        base_map, head_map, renames = base, head, {}

    violations = find_violations(base_map, head_map, renames=renames, config=config)
    for violation in violations:
        logger.warning("%s: %s (%s)", violation.path, violation.rule, violation.detail)
        print(f"{violation.path}: {violation.rule} ({violation.detail})", file=sys.stderr)
    if violations and not config.report_only:
        return 1
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    raise SystemExit(main())
