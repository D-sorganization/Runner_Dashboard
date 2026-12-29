"""HTTP router for TTL path/issue leases (``/api/v1/path-leases``, #3931 S1, #5278).

A local, fast lease primitive distinct from the GitHub-issue lease wrapped by
``/api/coordination/claims``: this one never touches GitHub and exists for a
pre-launch/pre-publish re-check hook (S2) so a dispatcher can atomically
reserve a path glob or ``issue:<n>`` before starting work.

#5278: ``epoch``/``run_id`` fencing, ``expect_epoch`` CAS (stale read ->
409) and a read-only ``GET /claim-log`` serve the one shared lease table.

Auth: reads use ``require_fleet_peer``; writes need ``coordination.write``
(same perimeter as ``routers/fleet_friction.py``).
"""

from __future__ import annotations

import math
from collections.abc import Callable
from contextlib import closing
from dataclasses import asdict
from typing import Annotated, Any, TypeVar

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from identity import require_fleet_peer, require_scope
from path_lease_store import LeaseConflictError, PathLeaseRecord, PathLeaseStore, default_path_lease_db_path
from pydantic import BaseModel, Field, field_validator

router = APIRouter(prefix="/api/v1/path-leases", tags=["path-leases"])
_require_writer = require_scope("coordination.write")
FleetPeer = Annotated[str, Depends(require_fleet_peer)]
_T = TypeVar("_T")


def _non_blank_str(field: str, value: Any) -> Any:
    """Claim-key text must be a non-blank string (422), never coerced."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-blank string, got {value!r}")
    return value


def _plain_ttl(value: Any) -> Any:
    """TTL must be a plain finite number (422 for bool/str/NaN/inf), never coerced."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"ttl_seconds must be a positive finite number, got {value!r}")
    try:
        finite = math.isfinite(value)
    except OverflowError:  # huge int: unrepresentable as float, so not finite here
        finite = False
    if not finite:
        raise ValueError(f"ttl_seconds must be a positive finite number, got {value!r}")
    return value


def _with_store(call: Callable[[PathLeaseStore], _T]) -> _T:
    """Close the request store on every exit, mapping conflicts to 409 and invalid inputs to 422."""
    try:
        with closing(PathLeaseStore(default_path_lease_db_path())) as store:
            return call(store)
    except LeaseConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class LeaseOut(BaseModel):
    lease_id: str
    repo: str
    scope: str
    owner: str
    acquired_at: float
    expires_at: float
    epoch: int = 1
    run_id: str | None = None

    @classmethod
    def from_record(cls, rec: PathLeaseRecord) -> LeaseOut:
        return cls(**asdict(rec))


class CheckOut(BaseModel):
    held: bool
    lease: LeaseOut | None


class ClaimLogEntryOut(BaseModel):
    event: str
    outcome: str
    owner: str | None = None
    lease_id: str | None = None
    epoch: int | None = None
    reason: str | None = None
    abandoned_lease_id: str | None = None
    at: float


class ClaimLogOut(BaseModel):
    repo: str
    scope: str
    entries: list[ClaimLogEntryOut]


class AcquireBody(BaseModel):
    repo: str = Field(min_length=1, max_length=200)
    scope: str = Field(min_length=1, max_length=500)
    owner: str = Field(min_length=1, max_length=128)
    ttl_seconds: float = Field(gt=0, le=86400)
    run_id: str | None = Field(default=None, max_length=128)
    expect_epoch: int | None = Field(default=None, ge=0)

    @field_validator("repo", "scope", "owner", mode="before")
    @classmethod
    def _identity_must_be_non_blank(cls, value: Any, info: Any) -> Any:
        return _non_blank_str(info.field_name, value)

    @field_validator("ttl_seconds", mode="before")
    @classmethod
    def _ttl_must_be_plain_number(cls, value: Any) -> Any:
        return _plain_ttl(value)

    @field_validator("expect_epoch", mode="before")
    @classmethod
    def _expect_epoch_must_be_plain_int(cls, value: Any) -> Any:
        # Refuse bool/float/str coercion (True->1) at the CAS boundary.
        if value is None:
            return value
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"expect_epoch must be None or a non-negative int, got {value!r}")
        return value

    @field_validator("run_id", mode="before")
    @classmethod
    def _run_id_must_be_blank_free_str(cls, value: Any) -> Any:
        if value is None:
            return value
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"run_id must be None or a non-blank string, got {value!r}")
        return value


class RenewBody(BaseModel):
    lease_id: str = Field(min_length=1, max_length=64)
    owner: str = Field(min_length=1, max_length=128)
    ttl_seconds: float = Field(gt=0, le=86400)

    @field_validator("lease_id", "owner", mode="before")
    @classmethod
    def _identity_must_be_non_blank(cls, value: Any, info: Any) -> Any:
        return _non_blank_str(info.field_name, value)

    @field_validator("ttl_seconds", mode="before")
    @classmethod
    def _ttl_must_be_plain_number(cls, value: Any) -> Any:
        return _plain_ttl(value)


class ReleaseBody(BaseModel):
    lease_id: str = Field(min_length=1, max_length=64)
    owner: str = Field(min_length=1, max_length=128)

    @field_validator("lease_id", "owner", mode="before")
    @classmethod
    def _identity_must_be_non_blank(cls, value: Any, info: Any) -> Any:
        return _non_blank_str(info.field_name, value)


@router.get("/check")
def check_lease(
    _peer: FleetPeer,
    repo: str = Query(min_length=1, max_length=200),
    scope: str = Query(min_length=1, max_length=500),
) -> CheckOut:
    rec = _with_store(lambda store: store.check(repo, scope))
    return CheckOut(held=rec is not None, lease=LeaseOut.from_record(rec) if rec else None)


@router.get("/claim-log")
def claim_log(
    _peer: FleetPeer,
    repo: str = Query(min_length=1, max_length=200),
    scope: str = Query(min_length=1, max_length=500),
    limit: int = Query(default=200, ge=1, le=1000),
) -> ClaimLogOut:
    entries = _with_store(lambda store: store.claim_log(repo, scope, limit=limit))
    return ClaimLogOut(repo=repo, scope=scope, entries=[ClaimLogEntryOut(**entry) for entry in entries])


@router.post("/acquire")
def acquire_lease(body: AcquireBody, _who: str = Depends(_require_writer)) -> LeaseOut:
    rec = _with_store(
        lambda store: store.acquire(
            body.repo, body.scope, body.owner, body.ttl_seconds, run_id=body.run_id, expect_epoch=body.expect_epoch
        )
    )
    return LeaseOut.from_record(rec)


@router.post("/renew")
def renew_lease(body: RenewBody, _who: str = Depends(_require_writer)) -> LeaseOut:
    rec = _with_store(lambda store: store.renew(body.lease_id, body.owner, body.ttl_seconds))
    return LeaseOut.from_record(rec)


@router.post("/release", status_code=204)
def release_lease(body: ReleaseBody, _who: str = Depends(_require_writer)) -> Response:
    _with_store(lambda store: store.release(body.lease_id, body.owner))
    return Response(status_code=204)
