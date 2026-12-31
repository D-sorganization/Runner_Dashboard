"""The installed ``agy`` lists no Gemini 3.8 model, so the hub must not name one (#5610)."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from staff.adapters import ADAPTERS  # noqa: E402

RETIRED = "gemini-3.8-flash"
# Files whose Gemini 3.8 names are not antigravity launch values.
EXEMPT = {
    "backend/model_catalog.py",  # the ``gemini`` CLI provider's own list
    "backend/staff/pricing.py",  # historical price rows, checked separately below
}
SOURCES = sorted(
    path
    for pattern in ("backend/**/*.py", "config/*.json", "scripts/*.py", "scripts/*.ps1")
    for path in ROOT.glob(pattern)
    if path.relative_to(ROOT).as_posix() not in EXEMPT
)


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.relative_to(ROOT).as_posix())
def test_no_launch_source_names_a_retired_agy_model(path: Path) -> None:
    assert RETIRED not in path.read_text(encoding="utf-8", errors="replace")


def test_antigravity_adapter_and_tiers_use_listed_models() -> None:
    adapter = ADAPTERS["antigravity"]
    tiers = json.loads((ROOT / "config" / "staff_model_tiers.json").read_text(encoding="utf-8"))
    chosen = [row["antigravity"] for row in tiers["models_by_tier"].values()]
    assert chosen == ["gemini-helium-medium", "gemini-helium-high", "gemini-helium-high"]
    assert adapter.default_model == "gemini-helium-high"
    assert set(chosen) <= set(adapter.models)
    assert not [m for m in adapter.models if re.match(re.escape(RETIRED), m)]


def test_antigravity_billing_default_is_a_listed_model() -> None:
    from staff.pricing import DEFAULT_MODEL

    assert DEFAULT_MODEL["antigravity"] == "gemini-helium-high"
