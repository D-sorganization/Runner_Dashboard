"""Fail-closed canary-receipt validation for the /rd-prompt lane (#4975).

RD#4969 covered the headless CLI surface only. This module records
whether a native Codex Desktop canary receipt exists; it never treats
a headless-CLI receipt (or an unattributed one) as satisfying the
Desktop canary. A satisfying receipt attests the desktop client and
the desktop surface together, binds a transcript digest, carries an
explicit verdict and lies inside the live canary window; the schema
is closed, so extra fields require a schema bump instead of silent
acceptance, and the bound file must be a canary transcript artifact so
a digest of an already-committed file cannot impersonate a run. Pure
validation performs no I/O; only the recorded-fixture gate reads the
evidence transcript to recompute its digest binding.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

CANARY_ISSUE_REF = 4975
DESKTOP_SURFACE = "codex_desktop"
CANARY_SCHEMA = "rd_prompt_canary.v1"
CANARY_PROMPT_ID = "rd-prompt"
CANARY_WINDOW = timedelta(days=30)
FUTURE_SKEW = timedelta(minutes=5)
_VERDICTS = frozenset({"pass", "fail"})
_PASS_VERDICT = "pass"
_TRANSCRIPT_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_REPO_ROOT = Path(__file__).resolve().parent.parent
RECORDED_CANARY_PATH = _REPO_ROOT / "tests" / "fixtures" / "rd_prompt_canary_4975.json"
_EVIDENCE_CHUNK_SIZE = 1024 * 1024
# The transcript must be an artifact of the #4975 desktop run: it lives beside
# the receipt document and carries the issue ref, so the digest of a file that
# is already committed cannot stand in for a captured transcript.
CANARY_EVIDENCE_DIR = PurePosixPath(RECORDED_CANARY_PATH.parent.relative_to(_REPO_ROOT).as_posix())
CANARY_TRANSCRIPT_PREFIX = f"rd_prompt_canary_{CANARY_ISSUE_REF}"
_TRANSCRIPT_SUFFIXES = frozenset({".txt", ".md", ".log", ".jsonl"})
KNOWN_RECEIPT_FIELDS = frozenset(
    {
        "schema",
        "client",
        "client_version",
        "prompt_id",
        "transcript_sha256",
        "surface",
        "issue_ref",
        "operator",
        "recorded_at",
        "evidence_path",
        "started_at",
        "finished_at",
        "verdict",
    }
)


class RdPromptCanaryRefusal(ValueError):
    """Raised when a receipt cannot satisfy the native Desktop canary."""


@dataclass(frozen=True)
class RdPromptCanaryReceipt:
    schema: str
    client: str
    client_version: str
    prompt_id: str
    transcript_sha256: str
    surface: str
    issue_ref: int
    operator: str
    recorded_at: str
    evidence_path: str
    started_at: datetime
    finished_at: datetime
    verdict: str


def _require_text(receipt: Mapping[str, Any], field: str) -> str:
    value = receipt.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RdPromptCanaryRefusal(f"canary receipt missing or blank: {field}")
    if value != value.strip():
        raise RdPromptCanaryRefusal(f"canary receipt field has surrounding whitespace: {field}")
    return value


def _require_exact(receipt: Mapping[str, Any], field: str, expected: str) -> str:
    value = receipt.get(field)
    if not isinstance(value, str) or not value.strip():
        raise RdPromptCanaryRefusal(f"canary receipt missing or blank: {field}")
    if value != expected:
        raise RdPromptCanaryRefusal(f"canary receipt {field} {value!r} is not exactly {expected!r}")
    return value


_SAFE_REPR_INT_LIMIT = 10**20


def _brief(value: object) -> str:
    """Return a refusal-message rendering that cannot recurse or overflow.

    Scalars are shown verbatim; containers, oversized ints and long
    strings only name their type, so a forged deeply nested value never
    reaches the repr recursion or int-conversion budgets.
    """
    if value is None or isinstance(value, bool):
        return repr(value)
    if isinstance(value, int) and -_SAFE_REPR_INT_LIMIT < value < _SAFE_REPR_INT_LIMIT:
        return repr(value)
    if isinstance(value, str) and len(value) <= 80:
        return repr(value)
    return f"<{type(value).__name__}>"


def _window_bounds(current: datetime) -> tuple[datetime, datetime]:
    """Return ``(canary floor, future ceiling)`` for the reference clock.

    A clock sitting on a ``datetime`` bound cannot drive the window
    offsets, so unrepresentable arithmetic is reported as a refusal
    instead of escaping ``OverflowError``.
    """
    try:
        return current - CANARY_WINDOW, current + FUTURE_SKEW
    except OverflowError as exc:
        raise RdPromptCanaryRefusal(
            f"canary validation clock {current.isoformat()} cannot span the canary window"
        ) from exc


def _resolve_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if not isinstance(now, datetime) or isinstance(now, bool):
        raise RdPromptCanaryRefusal("canary validation now is not a datetime")
    if now.tzinfo is None or now.utcoffset() is None:
        raise RdPromptCanaryRefusal("canary validation now has no timezone")
    # Pre-check the clock here so every entry point refuses a `now` that
    # cannot drive the window offsets, not just the validator.
    _window_bounds(now)
    return now


def validate_rd_prompt_canary_receipt(
    receipt: Mapping[str, Any],
    *,
    now: datetime | None = None,
) -> RdPromptCanaryReceipt:
    """Return the validated receipt or raise ``RdPromptCanaryRefusal``.

    Preconditions enforced fail-closed: the record matches the closed
    ``rd_prompt_canary.v1`` schema, client and surface both attest the
    native Desktop surface, the receipt is bound to #4975 and the
    canary prompt, the transcript digest is canonical lowercase hex,
    the verdict is exactly ``pass`` or ``fail``, the run window is
    ordered with both ends inside the canary window and not in the
    future beyond a small clock skew, a receipt recorded before
    its run finished beyond that skew is refused, and operator /
    recorded_at / evidence_path provenance is present, with evidence_path
    naming a #4975 transcript artifact. A receipt recorded after
    ``now`` (default: current UTC time) cannot describe a run that
    has happened, so it is refused.
    """
    if not isinstance(receipt, Mapping):
        raise RdPromptCanaryRefusal(f"canary receipt is not a mapping: {type(receipt).__name__}")
    for key in receipt:
        if not isinstance(key, str):
            raise RdPromptCanaryRefusal(f"canary receipt field name is not a string: {type(key).__name__}")
    unknown = sorted(set(receipt) - KNOWN_RECEIPT_FIELDS)
    if unknown:
        raise RdPromptCanaryRefusal(f"canary receipt has unknown field(s): {', '.join(unknown)}")
    current = _resolve_now(now)
    schema = _require_exact(receipt, "schema", CANARY_SCHEMA)
    surface = _require_exact(receipt, "surface", DESKTOP_SURFACE)
    client = _require_exact(receipt, "client", DESKTOP_SURFACE)
    issue_ref = receipt.get("issue_ref")
    if type(issue_ref) is not int or issue_ref != CANARY_ISSUE_REF:
        raise RdPromptCanaryRefusal(f"canary receipt issue_ref {_brief(issue_ref)} is not #{CANARY_ISSUE_REF}")
    prompt_id = _require_exact(receipt, "prompt_id", CANARY_PROMPT_ID)
    client_version = _require_text(receipt, "client_version")
    transcript_sha256 = _require_text(receipt, "transcript_sha256")
    if not _TRANSCRIPT_DIGEST.fullmatch(transcript_sha256):
        raise RdPromptCanaryRefusal("canary receipt transcript_sha256 is not 64 lowercase hex characters")
    verdict = receipt.get("verdict")
    if not isinstance(verdict, str) or verdict not in _VERDICTS:
        raise RdPromptCanaryRefusal(f"canary receipt verdict {_brief(verdict)} is not exactly 'pass' or 'fail'")
    recorded_at = _require_text(receipt, "recorded_at")
    recorded_dt = _require_aware_timestamp(recorded_at, "recorded_at")
    if recorded_dt > current:
        raise RdPromptCanaryRefusal(f"canary receipt recorded_at {recorded_at!r} is in the future")
    started_dt = _require_aware_timestamp(_require_text(receipt, "started_at"), "started_at")
    finished_dt = _require_aware_timestamp(_require_text(receipt, "finished_at"), "finished_at")
    if finished_dt < started_dt:
        raise RdPromptCanaryRefusal("canary receipt finished_at is before started_at")
    floor, ceiling = _window_bounds(current)
    if started_dt < floor or finished_dt < floor:
        raise RdPromptCanaryRefusal("canary receipt run window is older than the canary window")
    if started_dt > ceiling or finished_dt > ceiling:
        raise RdPromptCanaryRefusal("canary receipt run window is in the future")
    # recorded_at is provenance: a receipt cannot have been recorded
    # before the run it attests finished, beyond the same small clock
    # skew allowed on the window itself. Compare the difference, not a
    # shifted timestamp: ``recorded_dt`` keeps its own UTC offset, so
    # adding to it can leave the datetime range.
    if finished_dt - recorded_dt > FUTURE_SKEW:
        raise RdPromptCanaryRefusal("canary receipt recorded_at is before finished_at beyond clock skew")
    return RdPromptCanaryReceipt(
        schema=schema,
        client=client,
        client_version=client_version,
        prompt_id=prompt_id,
        transcript_sha256=transcript_sha256,
        surface=surface,
        issue_ref=issue_ref,
        operator=_require_text(receipt, "operator"),
        recorded_at=recorded_at,
        evidence_path=_require_repo_relative_evidence_path(receipt),
        started_at=started_dt,
        finished_at=finished_dt,
        verdict=verdict,
    )


def _require_aware_timestamp(value: str, field: str) -> datetime:
    if "T" not in value:
        raise RdPromptCanaryRefusal(f"canary receipt {field} {value!r} is not an ISO-8601 datetime")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RdPromptCanaryRefusal(f"canary receipt {field} {value!r} is not ISO-8601") from exc
    if parsed.tzinfo is None:
        raise RdPromptCanaryRefusal(f"canary receipt {field} {value!r} has no timezone")
    return parsed


def _is_canary_transcript_path(value: str) -> bool:
    """True only for a #4975 desktop transcript artifact path.

    One place states which file may serve as the transcript, so the rule
    and its refusal message cannot drift apart. The path is canonical:
    it must already be in normalized POSIX form, carry a lowercase
    suffix, and name a non-empty run after the prefix, so an alias that
    only reaches the artifact through normalization is refused.
    """
    parts = PurePosixPath(value)
    if parts.as_posix() != value:
        return False
    if parts.parent != CANARY_EVIDENCE_DIR:
        return False
    if not parts.name.startswith(CANARY_TRANSCRIPT_PREFIX):
        return False
    if parts.suffix not in _TRANSCRIPT_SUFFIXES:
        return False
    run = parts.stem[len(CANARY_TRANSCRIPT_PREFIX) :].removeprefix("_")
    return bool(run)


def _require_repo_relative_evidence_path(receipt: Mapping[str, Any]) -> str:
    value = _require_text(receipt, "evidence_path")
    if "\\" in value:
        raise RdPromptCanaryRefusal(f"canary receipt evidence_path {value!r} is not repo-relative")
    windows = PureWindowsPath(value)
    if windows.drive or windows.root or windows.is_absolute() or ".." in windows.parts:
        raise RdPromptCanaryRefusal(f"canary receipt evidence_path {value!r} is not repo-relative")
    posix = PurePosixPath(value)
    if posix.is_absolute() or ".." in posix.parts:
        raise RdPromptCanaryRefusal(f"canary receipt evidence_path {value!r} is not repo-relative")
    if not _is_canary_transcript_path(value):
        raise RdPromptCanaryRefusal(
            f"canary receipt evidence_path {_brief(value)} must name a {CANARY_TRANSCRIPT_PREFIX}"
            f"<run>.{'/'.join(sorted(_TRANSCRIPT_SUFFIXES))} transcript inside {CANARY_EVIDENCE_DIR}/"
        )
    return value


def is_rd_prompt_canary_satisfied(
    receipts: Iterable[Mapping[str, Any]],
    *,
    now: datetime | None = None,
) -> bool:
    """True only when the desktop receipts hold a passing canary run.

    Invalid or non-desktop receipts are skipped fail-closed and an
    honest ``fail`` verdict never satisfies. Two passing receipts for
    the same prompt with overlapping windows raise
    ``RdPromptCanaryRefusal``: a duplicate is how a relabelled
    headless run hides, so it must never resolve first-wins.
    """
    if receipts is None or isinstance(receipts, (str, bytes, Mapping)) or not isinstance(receipts, Iterable):
        raise RdPromptCanaryRefusal("canary receipts are not an iterable of receipt mappings")
    current = _resolve_now(now)
    passing: list[RdPromptCanaryReceipt] = []
    for receipt in receipts:
        try:
            validated = validate_rd_prompt_canary_receipt(receipt, now=current)
        except RdPromptCanaryRefusal:
            continue
        if validated.verdict == _PASS_VERDICT:
            passing.append(validated)
    if not passing:
        return False
    _reject_duplicate_pass_windows(passing)
    return True


def _reject_duplicate_pass_windows(passing: list[RdPromptCanaryReceipt]) -> None:
    ordered = list(passing)
    for index, first in enumerate(ordered):
        for second in ordered[index + 1 :]:
            if second.prompt_id != first.prompt_id:
                continue
            if first.started_at <= second.finished_at and second.started_at <= first.finished_at:
                raise RdPromptCanaryRefusal(
                    f"duplicate passing canary receipts for {first.prompt_id!r} with overlapping windows"
                )


def load_rd_prompt_canary_receipts(path: Path | None = None) -> list[Mapping[str, Any]]:
    """Load recorded receipts from ``path`` (default: the #4975 fixture).

    Accepts a bare JSON list or ``{"receipts": [...]}``. Missing,
    malformed, or wrongly-shaped files raise ``RdPromptCanaryRefusal``
    so callers fail closed instead of guessing. A crafted deeply
    nested document exhausts the JSON parser's own recursion budget,
    so that crash is converted into the same typed refusal.
    """
    if path is not None and not isinstance(path, os.PathLike):
        raise RdPromptCanaryRefusal(f"canary receipt path is not a path: {type(path).__name__}")
    target = RECORDED_CANARY_PATH if path is None else Path(path)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise RdPromptCanaryRefusal(f"canary receipt file unreadable: {target}") from exc
    receipts = raw.get("receipts") if isinstance(raw, Mapping) else raw
    if not isinstance(receipts, list) or not all(isinstance(item, Mapping) for item in receipts):
        raise RdPromptCanaryRefusal(f"canary receipt file has wrong shape: {target}")
    return list(receipts)


def _resolve_evidence_root(evidence_root: Path | None) -> Path:
    if evidence_root is None:
        return _REPO_ROOT
    if not isinstance(evidence_root, os.PathLike):
        raise RdPromptCanaryRefusal(f"canary evidence root is not a path: {type(evidence_root).__name__}")
    return Path(evidence_root).resolve()


def _evidence_digest_matches(receipt: Mapping[str, Any], root: Path) -> bool:
    """True only when the evidence file under ``root`` hashes to the claim.

    The digest alone is a claim; the recorded gate recomputes it from the
    transcript bytes so a forged or relabelled record cannot satisfy on
    stored fields. The transcript must also be non-empty: the sha256 of
    zero bytes is public, so an empty stand-in file proves nothing. Which
    file may serve as the transcript is constrained by the closed schema,
    which every receipt reaching satisfaction has already passed through.
    Unreadable, escaping, or mismatched evidence is False.
    """
    evidence_path = receipt.get("evidence_path")
    digest = receipt.get("transcript_sha256")
    if not isinstance(evidence_path, str) or not evidence_path.strip() or evidence_path != evidence_path.strip():
        return False
    if not isinstance(digest, str) or not _TRANSCRIPT_DIGEST.fullmatch(digest):
        return False
    relative = PurePosixPath(evidence_path)
    if "\\" in evidence_path or relative.is_absolute() or ".." in relative.parts or not relative.parts:
        return False
    seen_bytes = False
    try:
        target = (root / Path(*relative.parts)).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return False
        hasher = hashlib.sha256()
        with target.open("rb") as handle:
            for chunk in iter(lambda: handle.read(_EVIDENCE_CHUNK_SIZE), b""):
                seen_bytes = True
                hasher.update(chunk)
    except (OSError, RuntimeError, ValueError):
        return False
    return seen_bytes and hasher.hexdigest() == digest


def is_recorded_rd_prompt_canary_satisfied(
    path: Path | None = None,
    *,
    now: datetime | None = None,
    evidence_root: Path | None = None,
) -> bool:
    """True only when the recorded fixture holds a digest-bound Desktop pass.

    Each receipt's ``transcript_sha256`` is recomputed from the evidence
    file under ``evidence_root`` (default: the repository root); a forged
    digest or missing transcript never satisfies. A duplicated pass window
    propagates ``RdPromptCanaryRefusal`` so a double-recorded fixture fails
    loudly instead of reading as satisfied.
    """
    root = _resolve_evidence_root(evidence_root)
    try:
        receipts = load_rd_prompt_canary_receipts(path)
    except RdPromptCanaryRefusal:
        return False
    bound = [receipt for receipt in receipts if _evidence_digest_matches(receipt, root)]
    return is_rd_prompt_canary_satisfied(bound, now=now)
