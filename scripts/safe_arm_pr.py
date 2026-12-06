#!/usr/bin/env python3
"""The only arming entrypoint for event-driven auto-arm (#4919).

Delegates every mutation to ``scripts/automerge_guard.py``. Does not merge
directly, does not pass an admin flag, and does not add or remove labels.
``--retoggle`` disables auto-merge and re-enables it only when the guard
reports the PR unheld, with an independent PASS at the pinned head, auto-merge
already on, and the PR outside the merge queue.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from collections.abc import Sequence
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backend"
for _path in (_BACKEND, _ROOT):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from auto_arm_contract import AutoArmContractError, load_refusal_keys  # noqa: E402


def _load_guard() -> object:
    """Return the automerge_guard module, reusing one already imported by tests."""
    existing = sys.modules.get("automerge_guard")
    if existing is not None and hasattr(existing, "arm_auto_merge"):
        return existing
    path = Path(__file__).resolve().with_name("automerge_guard.py")
    spec = importlib.util.spec_from_file_location("automerge_guard", path)
    if spec is None or spec.loader is None:
        raise AutoArmContractError("automerge_guard.py is not loadable")
    module = importlib.util.module_from_spec(spec)
    sys.modules["automerge_guard"] = module
    spec.loader.exec_module(module)
    return module


def _refused(repo: str, pr: int, head: str, path: Path | None) -> bool:
    if path is None:
        return False
    key = (repo.casefold(), pr, head.casefold())
    return key in load_refusal_keys(path)


def _emit(action: str, event_id: str, head: str, result: str) -> None:
    sys.stdout.write(f"auto-arm action={action} event_id={event_id} head_sha={head} result={result}\n")


def _retoggle(guard: object, repo: str, pr: int, head: str, event_id: str) -> int:
    from shared_scripts.independent_exact_head_review import head_sha_matches  # noqa: PLC0415

    if not guard.check_token_identity(require_app_token=True):  # type: ignore[attr-defined]
        _emit("retoggle", event_id, head, "identity refused")
        return 2
    verdict = guard.evaluate_hold(repo, pr)  # type: ignore[attr-defined]
    if verdict.held or not verdict.pass_head_sha or not head_sha_matches(verdict.pass_head_sha, head):
        _emit("retoggle", event_id, head, "not eligible")
        return 1
    if not head_sha_matches(verdict.head_sha, head):
        _emit("retoggle", event_id, head, "head moved")
        return 1
    disposition = guard.read_merge_disposition(repo, pr)  # type: ignore[attr-defined]
    if not disposition.auto_merge_on or disposition.in_merge_queue:
        _emit("retoggle", event_id, head, "not a pre-approval retoggle")
        return 1

    def _revalidate() -> bool:
        again = guard.evaluate_hold(repo, pr)  # type: ignore[attr-defined]
        return bool(again.pass_head_sha) and not again.held and head_sha_matches(again.head_sha, head)

    _before, after, _again = guard.disarm_for_shepherd(  # type: ignore[attr-defined]
        repo,
        pr,
        detail="pre-approval auto-merge retoggle",
        head_sha=head,
        revalidate=_revalidate,
    )
    if after.auto_merge_on or after.in_merge_queue:
        _emit("retoggle", event_id, head, "disarm did not clear auto-merge")
        return 1
    result = guard.arm_auto_merge(  # type: ignore[attr-defined]
        repo,
        pr,
        strategy="squash",
        match_head_commit=head,
        require_pass=True,
    )
    if result.armed:
        _emit("retoggle", event_id, head, "retoggled")
        return 0
    _emit("retoggle", event_id, head, result.detail or "not armed")
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``safe_arm_pr.py owner/name pr --arm|--retoggle --match-head-commit SHA``.

    Pre: exactly one of ``--arm`` or ``--retoggle``. A head listed in
    ``arm-refusals.json`` exits 1 before any guard call.
    Post: ``--arm`` is ``automerge_guard.main`` with ``--require-pass`` and
    ``--require-app-token``. Exit 0 only when the guard armed or retoggled.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repo")
    parser.add_argument("pr", type=int)
    parser.add_argument("--arm", action="store_true")
    parser.add_argument("--retoggle", action="store_true")
    parser.add_argument("--match-head-commit", default="")
    parser.add_argument("--event-id", default="")
    parser.add_argument("--require-pass", action="store_true")
    parser.add_argument("--require-app-token", action="store_true")
    parser.add_argument("--refusals", default="", help="path to arm-refusals.json")
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.arm == args.retoggle:
        _emit("none", args.event_id, args.match_head_commit, "choose exactly one of --arm or --retoggle")
        return 2
    head = args.match_head_commit.strip()
    if not head:
        _emit("arm" if args.arm else "retoggle", args.event_id, head, "head pin required")
        return 1
    refusals = Path(args.refusals) if args.refusals else None
    try:
        if _refused(args.repo, args.pr, head, refusals):
            _emit("arm" if args.arm else "retoggle", args.event_id, head, "same-head refusal")
            return 1
    except AutoArmContractError as exc:
        _emit("arm" if args.arm else "retoggle", args.event_id, head, str(exc))
        return 1
    guard = _load_guard()
    if args.retoggle:
        return _retoggle(guard, args.repo, args.pr, head, args.event_id)
    forwarded = [
        args.repo,
        str(args.pr),
        "--arm",
        "--strategy",
        "squash",
        "--match-head-commit",
        head,
        "--require-pass",
        "--require-app-token",
    ]
    return int(guard.main(forwarded))  # type: ignore[attr-defined]


if __name__ == "__main__":
    raise SystemExit(main())
