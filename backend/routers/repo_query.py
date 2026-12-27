"""Shared FastAPI query validators for repository names and issue numbers."""

from __future__ import annotations

from typing import Annotated

from coordination.claim_keys import MAX_ISSUE_NUMBER
from coordination.models import REPO_PATTERN, bare_repo
from fastapi import HTTPException, Query
from pydantic import BeforeValidator


def _decimal_issue(value: object) -> str:
    """Require decimal digits before Pydantic can turn '1.0' into 1 or '1_0' into 10."""
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal():
        raise ValueError("issue must contain only decimal digits")
    return value


RepoQuery = Annotated[str, Query(pattern=REPO_PATTERN)]
ClaimIssueQuery = Annotated[int, Query(gt=0, le=MAX_ISSUE_NUMBER), BeforeValidator(_decimal_issue)]


def bare_repo_query(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return bare_repo(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
