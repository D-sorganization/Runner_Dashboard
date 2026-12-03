"""Review-arm status and direct-CLI verdict intake (Refs #4249, RM #3143)."""

# ruff: noqa: B008

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from identity import Principal, require_scope
from pydantic import BaseModel, ConfigDict, Field
from staff.independent_exact_head_verdict import (
    VerdictContextMismatch,
    VerdictPostError,
    fetch_pull_head_sha,
    publish_independent_exact_head_verdict,
)
from staff.review_arm import runtime
from staff.review_arm.cli_verdict import accept_direct_cli_verdict, receipt_payload

router = APIRouter(prefix="/api/staff", tags=["staff"])


class DirectCliVerdictRequest(BaseModel):
    """One desk-CLI ``STAFF_RESULT`` line. The head and PR come from that line."""

    model_config = ConfigDict(extra="forbid")

    repo: str = Field(min_length=1, max_length=200)
    result: str = Field(min_length=1, max_length=60_000)
    reviewer_model: str = Field(min_length=1, max_length=80)


@router.get("/review-arm/status")
async def review_arm_status(_peer: Principal = Depends(require_scope("staff.read"))) -> dict[str, Any]:
    """enabled, dry_run, host, queue depth, last intake/dispatch/verdict/arm times, recent decisions."""
    return runtime.status()


@router.post("/review-arm/verdicts")
async def post_direct_cli_verdict(
    body: DirectCliVerdictRequest,
    _peer: Principal = Depends(require_scope("staff.dispatch")),
) -> dict[str, Any]:
    """Publish a direct-CLI independent-review verdict. Does not arm the pull request."""
    try:
        receipt = accept_direct_cli_verdict(
            repo=body.repo,
            result_line=body.result,
            reviewer_model=body.reviewer_model,
            fetch_head=fetch_pull_head_sha,
            publish=publish_independent_exact_head_verdict,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except VerdictContextMismatch as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except VerdictPostError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return receipt_payload(receipt)
