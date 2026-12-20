"""Barb authority status (#5173).

``GET /barb/status`` (also ``/api/barb/status``) reports the measured RTO/RPO
of the last recorded failover rehearsal drill. Both stay ``null`` until a
real, manually authorised drill record exists at ``BARB_FAILOVER_RECORD``;
a forged or malformed record is reported as invalid, never trusted.
"""

# ruff: noqa: B008
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from barb_failover import BarbFailoverRecordError, status_from_record
from fastapi import APIRouter, Depends
from identity import require_fleet_peer

log = logging.getLogger("dashboard.barb")
router = APIRouter(tags=["barb"])

RECORD_ENV = "BARB_FAILOVER_RECORD"


def _load_record() -> dict[str, Any] | None:
    raw_path = os.environ.get(RECORD_ENV, "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise BarbFailoverRecordError("record file must contain a JSON object")
    return data


@router.get("/barb/status")
@router.get("/api/barb/status")
def barb_status(_peer: Any = Depends(require_fleet_peer)) -> dict[str, Any]:
    """Measured RTO/RPO; null until a verified drill is recorded."""
    try:
        return status_from_record(_load_record())
    except (BarbFailoverRecordError, ValueError, OSError) as exc:
        log.warning("barb failover record invalid: %s", exc)
        payload = status_from_record(None)
        payload["record_invalid"] = True
        return payload
