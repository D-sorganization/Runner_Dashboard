"""Barb authority status (#5173).

``GET /barb/status`` (also ``/api/barb/status``) reports the measured RTO/RPO
of the last recorded failover rehearsal drill. Both stay ``null`` until a
real, manually authorised drill record exists at ``BARB_FAILOVER_RECORD``;
a forged or malformed record is reported as invalid, never trusted.
"""

# ruff: noqa: B008
from __future__ import annotations

from typing import Any

from barb_failover import RECORD_ENV, status_from_env
from fastapi import APIRouter, Depends
from identity import Principal, require_scope

router = APIRouter(tags=["barb"])


@router.get("/barb/status")
@router.get("/api/barb/status")
def barb_status(_caller: Principal = Depends(require_scope("staff.read"))) -> dict[str, Any]:
    """Measured RTO/RPO; null until a verified drill is recorded."""
    return status_from_env()


__all__ = ["RECORD_ENV", "barb_status", "router"]
