"""FC-021 (#5147): only the owner and Barb may authorize a retry.

RD#4709 once admitted ``d-sorggeneralagent[bot]`` and ``d-sorggeminiagent[bot]``.
The shared fleet App bots and ``openbotgit`` are now excluded pending their
Board/Dieter allowlist disposition, so they cannot clear an owner hold.
"""

from __future__ import annotations

import pytest
from coordination.merge_shepherd_requeue import _authorized_retry_author


@pytest.mark.unit
@pytest.mark.parametrize(
    "login",
    [
        "d-sorggeneralagent[bot]",
        "d-sorggeminiagent[bot]",
        "d-sorggeneralagent",
        "d-sorggeminiagent",
        "openbotgit[bot]",
    ],
)
def test_shared_bots_are_not_authorized(login: str) -> None:
    assert _authorized_retry_author(login) is False


@pytest.mark.unit
@pytest.mark.parametrize("login", ["dieterolson", "openbot-barb", "openbot-barb[bot]"])
def test_owner_and_barb_are_authorized(login: str) -> None:
    assert _authorized_retry_author(login) is True


@pytest.mark.unit
def test_unauthorized_bot_login_rejected() -> None:
    assert _authorized_retry_author("randombot[bot]") is False


@pytest.mark.unit
def test_empty_login_rejected() -> None:
    assert _authorized_retry_author("") is False


@pytest.mark.unit
def test_partial_name_match_rejected() -> None:
    """'barb' inside a different login is not authority — exact match only."""
    assert _authorized_retry_author("evil-barb[bot]") is False
