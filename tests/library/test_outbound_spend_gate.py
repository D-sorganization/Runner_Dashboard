"""ADR 0009 PUBLIC-only outbound fence and pre-call spend reservation (#5159).

Paid retrieval (Alexandria PR 4) may only send ``Level.PUBLIC`` text, and only
after a spend reservation is recorded against an isolated credit budget. This
slice ships the gates with no network client at all.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from library import outbound_fence as fence
from library import spend_gate as sg
from private_mode import Level

pytestmark = pytest.mark.unit

START = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)  # 09:00 PT
SKU = "discoveryengine.rank"
CREDIT = "credit-genai-trial"


# --- PUBLIC-only outbound fence -------------------------------------------


def test_public_payload_passes_through_unchanged() -> None:
    items = [fence.OutboundItem("public passage one", Level.PUBLIC), fence.OutboundItem("two", Level.PUBLIC)]
    assert fence.require_public_payload(items) == ("public passage one", "two")


@pytest.mark.parametrize("level", [Level.INTERNAL, Level.SENSITIVE])
def test_non_public_item_refuses_whole_payload_without_echo(level: Level) -> None:
    private_text = "enterprise-private-passage-text"
    items = [fence.OutboundItem("ok", Level.PUBLIC), fence.OutboundItem(private_text, level)]
    with pytest.raises(fence.OutboundFenceViolation) as err:
        fence.require_public_payload(items)
    assert private_text not in str(err.value)
    assert "index 1" in str(err.value)


def test_unclassified_item_fails_closed() -> None:
    with pytest.raises(fence.OutboundFenceViolation):
        fence.require_public_payload([fence.OutboundItem("x", 0)])  # type: ignore[arg-type]


def test_empty_payload_is_refused() -> None:
    with pytest.raises(fence.OutboundFenceViolation):
        fence.require_public_payload([])


# --- spend reservation gate ----------------------------------------------


def _gate(tmp_path: Path, **overrides: object) -> sg.SpendGate:
    policy = {
        "project_id": "alexandria-credits-a",
        "credit_id": CREDIT,
        "allowed_skus": frozenset({SKU}),
        "budget_cents": 1_000,
        "not_before": START,
        "canary_max_calls": 2,
        **overrides,
    }
    return sg.SpendGate(tmp_path / "spend.sqlite", sg.CreditPolicy(**policy))  # type: ignore[arg-type]


def test_no_reservation_before_start(tmp_path: Path) -> None:
    with pytest.raises(sg.SpendRefused, match="before"):
        _gate(tmp_path).reserve(SKU, 10, now=START - timedelta(seconds=1))


def test_unlisted_sku_is_refused(tmp_path: Path) -> None:
    with pytest.raises(sg.SpendRefused, match="sku"):
        _gate(tmp_path).reserve("aiplatform.gemini", 10, now=START)


def test_reservations_count_against_budget_before_settlement(tmp_path: Path) -> None:
    gate = _gate(tmp_path, canary_max_calls=10)
    gate.reserve(SKU, 600, now=START)
    with pytest.raises(sg.SpendRefused, match="budget"):
        gate.reserve(SKU, 500, now=START)


def test_settlement_replaces_estimate_with_actual(tmp_path: Path) -> None:
    gate = _gate(tmp_path, canary_max_calls=10)
    first = gate.reserve(SKU, 600, now=START)
    gate.settle(first, actual_cents=100)
    gate.reserve(SKU, 800, now=START)
    assert gate.committed_cents() == 900
    with pytest.raises(ValueError):
        gate.settle(first, actual_cents=1)


def test_canaries_are_bounded_until_billing_is_verified(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    gate.reserve(SKU, 1, now=START)
    gate.reserve(SKU, 1, now=START)
    with pytest.raises(sg.SpendRefused, match="canary"):
        gate.reserve(SKU, 1, now=START)

    gate.verify_billing_export([sg.BillingRow(sku=SKU, credit_id=CREDIT, uncovered_cents=0)])
    gate.reserve(SKU, 1, now=START)


@pytest.mark.parametrize(
    "row",
    [
        sg.BillingRow(sku=SKU, credit_id=CREDIT, uncovered_cents=3),
        sg.BillingRow(sku=SKU, credit_id="some-other-credit", uncovered_cents=0),
        sg.BillingRow(sku="aiplatform.gemini", credit_id=CREDIT, uncovered_cents=0),
    ],
)
def test_bad_billing_export_halts_the_gate(tmp_path: Path, row: sg.BillingRow) -> None:
    gate = _gate(tmp_path)
    with pytest.raises(sg.SpendRefused, match="halt"):
        gate.verify_billing_export([row])
    with pytest.raises(sg.SpendRefused, match="halt"):
        gate.reserve(SKU, 1, now=START)


def test_state_survives_reopen(tmp_path: Path) -> None:
    _gate(tmp_path, canary_max_calls=10).reserve(SKU, 700, now=START)
    with pytest.raises(sg.SpendRefused, match="budget"):
        _gate(tmp_path, canary_max_calls=10).reserve(SKU, 400, now=START)


def test_non_positive_estimate_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _gate(tmp_path).reserve(SKU, 0, now=START)


# --- combined authorization ------------------------------------------------


def test_authorize_checks_fence_before_reserving(tmp_path: Path) -> None:
    gate = _gate(tmp_path)
    with pytest.raises(fence.OutboundFenceViolation):
        sg.authorize_outbound(gate, [fence.OutboundItem("x", Level.INTERNAL)], sku=SKU, estimate_cents=5, now=START)
    assert gate.committed_cents() == 0

    texts, reservation = sg.authorize_outbound(
        gate, [fence.OutboundItem("x", Level.PUBLIC)], sku=SKU, estimate_cents=5, now=START
    )
    assert texts == ("x",) and reservation.estimate_cents == 5
    assert gate.committed_cents() == 5


def test_billing_verification_is_per_sku(tmp_path: Path) -> None:
    other = "discoveryengine.grounding"
    gate = _gate(tmp_path, allowed_skus=frozenset({SKU, other}), canary_max_calls=1)
    gate.reserve(SKU, 1, now=START)
    gate.verify_billing_export([sg.BillingRow(sku=other, credit_id=CREDIT, uncovered_cents=0)])
    with pytest.raises(sg.SpendRefused, match="canary"):
        gate.reserve(SKU, 1, now=START)
    gate.reserve(other, 1, now=START)


def test_concurrent_reservations_never_exceed_budget(tmp_path: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _gate(tmp_path, canary_max_calls=100)

    def attempt(_: int) -> bool:
        try:
            _gate(tmp_path, canary_max_calls=100).reserve(SKU, 100, now=START)
        except sg.SpendRefused:
            return False
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(attempt, range(24)))

    assert sum(results) == 10
    assert _gate(tmp_path, canary_max_calls=100).committed_cents() == 1_000
