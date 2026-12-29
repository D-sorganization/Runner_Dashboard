"""An epoch number alone cannot establish who held a work lease (#5509)."""

from pathlib import Path

import pytest
from lane_exit import LaneExitConfig, LaneExitService, LeaseConflictError


@pytest.mark.parametrize("source", ["renewed", "released", "abandoned", "row"])
@pytest.mark.parametrize("field", ["holder", "lane_id", "run_id", "head_sha"])
def test_lineage_binds_each_decision_and_row_to_its_mint(tmp_path: Path, source: str, field: str) -> None:
    now = 100.0
    service = LaneExitService(tmp_path / "leases.db", config=LaneExitConfig("", "", ""), clock=lambda: now)
    key = ("project", "pr", 42)
    claim = dict(repo="Project", item_type="pr", item_number=42, ttl_sec=30)
    first = dict(holder="one", lane_id="a", run_id="run-1", head_sha="a" * 40)
    second = dict(holder="two", lane_id="b", run_id="run-2", head_sha="b" * 40)
    lease = service.claim({**claim, **first})
    with pytest.raises(LeaseConflictError, match="held"):
        service.claim({**claim, **second})
    service.claim({**claim, **first, "lease_token": lease["lease_token"]})
    if source == "abandoned":
        now += 30
    else:
        service.release({**claim, "holder": first["holder"], "lease_token": lease["lease_token"]})
    service.claim({**claim, **second})
    assert service.verify_work_lease_lineage(*key) == []

    # Swap one field between generations without changing epochs or event order.
    if source == "row":
        changed = service._db.execute(f"UPDATE work_leases SET {field}=?", (first[field],))
        expected = "work lease row identity mismatch epoch=2"
    else:
        changed = service._db.execute(
            f"UPDATE work_lease_log SET {field}=? WHERE event=? AND outcome='accepted'", (second[field], source)
        )
        expected = f"{source} identity mismatch epoch=1"
    assert changed.rowcount == 1
    errors = [expected]
    if source in {"released", "abandoned"}:
        errors.append("mint epoch=2 without closure of epoch=1")
    assert service.verify_work_lease_lineage(*key) == errors
