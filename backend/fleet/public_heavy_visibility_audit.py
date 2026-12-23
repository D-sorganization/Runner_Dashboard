"""Offline runner-group visibility & pool-readiness auditor for the public-heavy pool (#3995).

Pure stdlib-only cross-check between the public-heavy manifest, the org
runner-group policy and two ``/api/queue/diagnose`` snapshots; live runner
provisioning stays a manual ops step. All contracts are explicit raises, so
behaviour is identical under ``python -O`` (zero ``assert`` statements).
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Final

EXPECTED_VISIBILITY: Final[str] = "selected"
EXPECTED_SCHEMA_VERSION: Final[int] = 1
FORBIDDEN_WORKAROUND_POOLS: Final[frozenset[str]] = frozenset({"d-sorg-fleet"})


class PublicHeavyAuditError(ValueError):
    """A DbC precondition of the public-heavy audit was violated."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code


def _require(condition: bool, code: str, message: str) -> None:
    if not condition:
        raise PublicHeavyAuditError(code, message)


def _normalize_name(value: str) -> str:
    return value.strip().casefold()


def _require_str(value: Any, name: str, code: str = "INVALID_STR_FIELD") -> str:
    _require(isinstance(value, str) and value.strip() != "", code, f"{name} must be a non-empty string")
    return value


def _require_non_neg_int(value: Any, name: str) -> int:
    _require(type(value) is int and value >= 0, "INVALID_INT_FIELD", f"{name} must be a non-negative int")
    return value


def _require_finite_float(value: Any, name: str, *, minimum: float, exclusive: bool = False) -> float:
    real = not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(float(value))
    _require(real, "INVALID_FLOAT_FIELD", f"{name} must be a finite real number")
    number = float(value)
    _require(number > minimum if exclusive else number >= minimum, "INVALID_FLOAT_FIELD", f"{name} below {minimum!r}")
    return number


def _require_str_tuple(value: Any, name: str) -> tuple[str, ...]:
    _require(
        isinstance(value, tuple) and all(isinstance(item, str) and item.strip() != "" for item in value),
        "INVALID_TUPLE_FIELD",
        f"{name} must be a tuple of non-empty strings",
    )
    return value


@dataclass(frozen=True, slots=True)
class RunnerGroupPolicySnapshot:
    """Flat view of the org runner-group settings an operator read from GitHub."""

    name: str
    visibility: str
    allows_public_repositories: bool
    environment: str
    selected_repositories: tuple[str, ...]

    def __post_init__(self) -> None:
        _require_str(self.name, "runner_group.name")
        _require_str(self.visibility, "runner_group.visibility")
        if not isinstance(self.allows_public_repositories, bool):
            raise PublicHeavyAuditError("INVALID_BOOL_FIELD", "allows_public_repositories must be a strict bool")
        _require_str(self.environment, "runner_group.environment")
        _require_str_tuple(self.selected_repositories, "runner_group.selected_repositories")


@dataclass(frozen=True, slots=True)
class DiagnoseSnapshot:
    """Flat view of one ``GET /api/queue/diagnose`` snapshot."""

    online_runners_with_label: int
    label_mismatch_count: int
    matched_pool: str | None
    serving_pools: tuple[str, ...]
    snapshot_age_sec: float

    def __post_init__(self) -> None:
        _require_non_neg_int(self.online_runners_with_label, "online_runners_with_label")
        _require_non_neg_int(self.label_mismatch_count, "label_mismatch_count")
        pool = self.matched_pool
        if pool is not None and (not isinstance(pool, str) or not pool.strip()):
            raise PublicHeavyAuditError("INVALID_STR_FIELD", "matched_pool must be None or a non-empty string")
        _require_str_tuple(self.serving_pools, "serving_pools")
        _require_finite_float(self.snapshot_age_sec, "snapshot_age_sec", minimum=0.0)


@dataclass(frozen=True, slots=True)
class PoolReadinessAuditReport:
    """Verdict of one readiness audit; ``violations`` is sorted and de-duplicated."""

    passed: bool
    pool_name: str
    environment: str
    online_runners_with_label: int
    label_mismatch_drop: int
    violations: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.passed is not (len(self.violations) == 0):
            raise PublicHeavyAuditError("INVALID_REPORT", "passed must be True exactly when violations is empty")
        if self.violations != tuple(sorted(set(self.violations))):
            raise PublicHeavyAuditError("INVALID_REPORT", "violations must be sorted, unique codes")

    def to_json(self) -> str:
        return json.dumps(asdict(self), sort_keys=True, allow_nan=False)


def _reject_constant(constant: str) -> float:
    raise PublicHeavyAuditError("NON_FINITE_JSON", f"manifest JSON contains non-finite constant {constant!r}")


def _require_named_seq(value: Any, name: str, *, owner_repo: bool) -> frozenset[str]:
    shape = "owner/repo strings" if owner_repo else "non-empty strings"
    _require(
        isinstance(value, Sequence) and not isinstance(value, str),
        "INVALID_MANIFEST",
        f"manifest.{name} must be a sequence of {shape}",
    )
    names: list[str] = []
    for item in value:
        valid = isinstance(item, str) and item.strip() != "" and (not owner_repo or "/" in item.strip())
        _require(valid, "INVALID_MANIFEST", f"manifest.{name} entries must be {shape}")
        names.append(_normalize_name(item))
    _require(bool(names), "INVALID_MANIFEST", f"manifest.{name} must not be empty")
    return frozenset(names)


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PublicHeavyAuditError("INVALID_MANIFEST", f"{name} must be a mapping")
    return value


def _validate_jobs(value: Any) -> None:
    _require(
        isinstance(value, Sequence) and not isinstance(value, str) and bool(value),
        "INVALID_MANIFEST",
        "manifest.jobs must be a non-empty sequence",
    )
    for entry in value:
        job = _require_mapping(entry, "manifest.jobs entry")
        _require_str(job.get("workflow"), "manifest.jobs[].workflow", "INVALID_MANIFEST")
        _require_str(job.get("job_id"), "manifest.jobs[].job_id", "INVALID_MANIFEST")


def _validate_manifest(manifest: Mapping[str, Any]) -> tuple[str, frozenset[str], frozenset[str]]:
    """Pre: manifest satisfies a supported schema; Post: (pool, allowed repos, environments) folded.

    Two shapes are accepted, both deriving the expected pool/environment from the
    manifest itself (nothing hard-coded): the repository manifest
    ``config/public_repo_heavy_jobs.json``
    (``group_label``/``environment``/``jobs``/``allowed_repositories``) and the #3995 schema
    (``schema_version``/``pool_name``/``allowed_repositories``/``environment_policy``).
    Both shapes must carry ``allowed_repositories``.
    """
    _require(isinstance(manifest, Mapping), "INVALID_MANIFEST", "manifest must be a mapping")
    if "group_label" in manifest or "jobs" in manifest:
        pool = _require_str(manifest.get("group_label"), "manifest.group_label", "INVALID_MANIFEST")
        environment = _require_str(manifest.get("environment"), "manifest.environment", "INVALID_MANIFEST")
        _validate_jobs(manifest.get("jobs"))
        allowed = _require_named_seq(manifest.get("allowed_repositories"), "allowed_repositories", owner_repo=True)
        if "environment_policy" in manifest:
            policy = _require_mapping(manifest.get("environment_policy"), "manifest.environment_policy")
            environments = _require_named_seq(
                policy.get("allowed_environments"), "environment_policy.allowed_environments", owner_repo=False
            )
        else:
            environments = frozenset({_normalize_name(environment)})
        return _normalize_name(pool), allowed, environments
    schema = manifest.get("schema_version")
    _require(type(schema) is int and schema == EXPECTED_SCHEMA_VERSION, "INVALID_MANIFEST", "schema_version must be 1")
    pool = _require_str(manifest.get("pool_name"), "manifest.pool_name", "INVALID_MANIFEST")
    allowed_legacy = _require_named_seq(manifest.get("allowed_repositories"), "allowed_repositories", owner_repo=True)
    policy_legacy = _require_mapping(manifest.get("environment_policy"), "manifest.environment_policy")
    environments_legacy = _require_named_seq(
        policy_legacy.get("allowed_environments"), "environment_policy.allowed_environments", owner_repo=False
    )
    return _normalize_name(pool), allowed_legacy, environments_legacy


def load_public_heavy_manifest(path: Path) -> dict[str, Any]:
    """Read a manifest file; reject MISSING_MANIFEST, INVALID_JSON and NON_FINITE_JSON."""
    _require(isinstance(path, Path), "INVALID_PATH", "manifest path must be a pathlib.Path")
    if not path.is_file():
        raise PublicHeavyAuditError("MISSING_MANIFEST", f"manifest not found at {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise PublicHeavyAuditError("INVALID_JSON", f"manifest is not valid UTF-8: {path}") from exc
    try:
        payload = json.loads(text, parse_constant=_reject_constant)
    except PublicHeavyAuditError:
        raise
    except ValueError as exc:
        raise PublicHeavyAuditError("INVALID_JSON", f"manifest is not valid JSON: {exc}") from exc
    _require(isinstance(payload, dict), "INVALID_JSON", "manifest top level must be a JSON object")
    return payload


def _validated_visibility_map(repo_visibility_map: Mapping[str, bool]) -> dict[str, bool]:
    if not isinstance(repo_visibility_map, Mapping):
        raise PublicHeavyAuditError("INVALID_REPO_VISIBILITY_MAP", "repo_visibility_map must be a mapping")
    folded: dict[str, bool] = {}
    for key, value in repo_visibility_map.items():
        _require_str(key, "repo_visibility_map key", "INVALID_REPO_VISIBILITY_MAP")
        _require(isinstance(value, bool), "INVALID_REPO_VISIBILITY_MAP", f"visibility of {key!r} must be a strict bool")
        folded[_normalize_name(key)] = value
    return folded


def _policy_violations(
    runner_group: RunnerGroupPolicySnapshot,
    expected_pool: str,
    allowed: frozenset[str],
    environments: frozenset[str],
    visibility: dict[str, bool],
) -> list[str]:
    violations: list[str] = []
    if _normalize_name(runner_group.name) != expected_pool:
        violations.append("INVALID_POOL_NAME")
    if _normalize_name(runner_group.visibility) != EXPECTED_VISIBILITY:
        violations.append("INVALID_VISIBILITY")
    if not runner_group.allows_public_repositories:
        violations.append("PUBLIC_REPOS_DISABLED")
    environment = _normalize_name(runner_group.environment)
    if environment not in environments:
        violations.append("INVALID_ENVIRONMENT")
    if not runner_group.selected_repositories:
        violations.append("NO_SELECTED_REPOSITORIES")
    for repo in runner_group.selected_repositories:
        name = _normalize_name(repo)
        if name not in allowed:
            violations.append("UNALLOWLISTED_REPOSITORY")
        elif visibility.get(name) is not False:
            violations.append("PRIVATE_OR_UNKNOWN_REPOSITORY")
    return violations


def _readiness_violations(
    diagnose_before: DiagnoseSnapshot,
    diagnose_after: DiagnoseSnapshot,
    max_snapshot_age_sec: float,
    expected_pool: str,
) -> list[str]:
    violations: list[str] = []
    if diagnose_after.online_runners_with_label == 0:
        violations.append("NO_ONLINE_RUNNERS")
    after = diagnose_after.label_mismatch_count
    if after > 0:
        violations.append("LABEL_MISMATCH_NOT_DROPPED")
    after_pools = {_normalize_name(pool) for pool in diagnose_after.serving_pools}
    if diagnose_after.matched_pool is not None:
        after_pools.add(_normalize_name(diagnose_after.matched_pool))
    matched = diagnose_after.matched_pool
    if expected_pool not in after_pools or (matched is not None and _normalize_name(matched) != expected_pool):
        violations.append("SERVING_POOL_MISMATCH")
    if after_pools & FORBIDDEN_WORKAROUND_POOLS:
        violations.append("FORBIDDEN_RELABEL_WORKAROUND")
    stale = (
        diagnose_before.snapshot_age_sec > max_snapshot_age_sec
        or diagnose_after.snapshot_age_sec > max_snapshot_age_sec
    )
    if stale:
        violations.append("STALE_DIAGNOSE_SNAPSHOT")
    return violations


def audit_public_heavy_readiness(
    *,
    manifest: Mapping[str, Any],
    runner_group: RunnerGroupPolicySnapshot,
    repo_visibility_map: Mapping[str, bool],
    diagnose_before: DiagnoseSnapshot,
    diagnose_after: DiagnoseSnapshot,
    max_snapshot_age_sec: float = 300.0,
) -> PoolReadinessAuditReport:
    """Cross-check policy and diagnose evidence; fail closed on any gap, inputs unmutated.

    Pre: typed DTOs, a schema-valid manifest (repository ``group_label`` shape or the
    #3995 ``schema_version`` shape), strict-bool visibility map (``True`` means
    the repository is private) and a
    positive finite ``max_snapshot_age_sec``. Post: sorted unique violation codes
    and ``passed`` iff the violation list is empty.
    """
    if not isinstance(runner_group, RunnerGroupPolicySnapshot):
        raise PublicHeavyAuditError("INVALID_INPUT", "runner_group must be a RunnerGroupPolicySnapshot")
    if not (isinstance(diagnose_before, DiagnoseSnapshot) and isinstance(diagnose_after, DiagnoseSnapshot)):
        raise PublicHeavyAuditError("INVALID_INPUT", "diagnose snapshots must be DiagnoseSnapshot instances")
    age_limit = _require_finite_float(max_snapshot_age_sec, "max_snapshot_age_sec", minimum=0.0, exclusive=True)
    expected_pool, allowed, environments = _validate_manifest(manifest)
    visibility = _validated_visibility_map(repo_visibility_map)
    violations = _policy_violations(runner_group, expected_pool, allowed, environments, visibility)
    violations += _readiness_violations(diagnose_before, diagnose_after, age_limit, expected_pool)
    unique = tuple(sorted(set(violations)))
    return PoolReadinessAuditReport(
        passed=len(unique) == 0,
        pool_name=runner_group.name,
        environment=runner_group.environment,
        online_runners_with_label=diagnose_after.online_runners_with_label,
        label_mismatch_drop=diagnose_before.label_mismatch_count - diagnose_after.label_mismatch_count,
        violations=unique,
    )
