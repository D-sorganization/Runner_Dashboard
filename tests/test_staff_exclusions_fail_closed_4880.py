"""#4880 invariant: an unreadable dispatch-exclusions store fails CLOSED.

``ExclusionsList.blocking()`` is the single gate behind the dispatch 409, retry
admission and both scheduler skip paths. On main it returned ``None`` (dispatch
proceeds) whenever the store was corrupt, unreadable or held one invalid entry,
silently disabling every exclusion. These tests pin the fail-closed contract.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from staff.exclusions import STORE_UNREADABLE_ID, ExclusionsList, ExclusionsStoreUnreadable


@pytest.fixture
def store_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "excl.json"
    monkeypatch.setenv("STAFF_EXCLUSIONS_FILE", str(path))
    return path


CORRUPT_PAYLOADS = [
    pytest.param("{not json", id="malformed-json"),
    pytest.param(json.dumps({"exclusions": [{"repo": "T", "owner": "o"}]}), id="entry-missing-reason"),
    pytest.param(
        json.dumps({"exclusions": [{"repo": "T", "owner": "o", "reason": "r", "issue": "x"}]}), id="bad-issue"
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize("payload", CORRUPT_PAYLOADS)
def test_unreadable_store_blocks_every_target(store_file: Path, payload: str) -> None:
    store_file.write_text(payload, encoding="utf-8")
    hit = ExclusionsList().blocking("AnyRepo", issue=7, paths=["src/x.py"])
    assert hit is not None, "unreadable exclusions store must fail closed, not open"
    assert hit.id == STORE_UNREADABLE_ID
    assert "unreadable" in hit.reason


@pytest.mark.unit
def test_unreadable_store_blocks_whole_repo_scheduler_probe(store_file: Path) -> None:
    store_file.write_text("{not json", encoding="utf-8")
    assert ExclusionsList().blocking("UpstreamDrift") is not None


@pytest.mark.unit
def test_os_error_on_read_fails_closed(store_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store_file.write_text(json.dumps({"exclusions": []}), encoding="utf-8")

    def _boom(*_a: object, **_k: object) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", _boom)
    assert ExclusionsList().blocking("T", issue=1) is not None


@pytest.mark.unit
def test_missing_store_is_empty_not_unreadable(store_file: Path) -> None:
    assert not store_file.exists()
    assert ExclusionsList().blocking("T", issue=1) is None


@pytest.mark.unit
def test_add_and_remove_refuse_to_overwrite_unreadable_store(store_file: Path) -> None:
    store_file.write_text("{not json", encoding="utf-8")
    lst = ExclusionsList()
    with pytest.raises(ExclusionsStoreUnreadable):
        lst.add({"repo": "T", "owner": "o", "reason": "r"})
    with pytest.raises(ExclusionsStoreUnreadable):
        lst.remove("excl-anything")
    assert store_file.read_text(encoding="utf-8") == "{not json", "corrupt store must be preserved for repair"


@pytest.mark.unit
def test_readable_store_unchanged(store_file: Path) -> None:
    lst = ExclusionsList()
    lst.add({"repo": "T", "issue": 1, "owner": "o", "reason": "r"})
    assert lst.blocking("T", issue=1) is not None
    assert lst.blocking("T", issue=2) is None


@pytest.mark.unit
def test_write_routes_return_503_on_unreadable_store(store_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from identity import Principal, require_scope
    from routers import staff_exclusions

    op = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["staff.read", "staff.holds.write"])
    monkeypatch.setattr(staff_exclusions, "record_audit", lambda **kw: 0)
    app = FastAPI()
    app.include_router(staff_exclusions.router, prefix="/api/staff")
    app.dependency_overrides[require_scope("staff.read")] = lambda: op
    app.dependency_overrides[require_scope("staff.holds.write")] = lambda: op
    store_file.write_text("{not json", encoding="utf-8")
    with TestClient(app) as c:
        hdr = {"X-Requested-With": "XMLHttpRequest"}
        post = c.post("/api/staff/exclusions", json={"repo": "T", "owner": "o", "reason": "r"}, headers=hdr)
        delete = c.delete("/api/staff/exclusions/excl-x", headers=hdr)
    assert post.status_code == 503, post.text
    assert delete.status_code == 503, delete.text
    assert store_file.read_text(encoding="utf-8") == "{not json"


# Review relay run-67d116931dbc + Grok exact-head review at 408ebc6a: shape
# violations that are valid JSON must refuse too, not be silently filtered or
# escape load_strict as an uncaught TypeError (which bypasses the 503 mapping).
INVALID_SHAPE_PAYLOADS = [
    pytest.param(json.dumps({"exclusions": [None]}), id="null-entry"),
    pytest.param(json.dumps({"exclusions": "broken"}), id="string-collection"),
    pytest.param(json.dumps({"exclusions": None}), id="null-collection"),
    pytest.param("null", id="null-store"),
    pytest.param("5", id="numeric-store"),
]


@pytest.mark.unit
@pytest.mark.parametrize("payload", INVALID_SHAPE_PAYLOADS)
def test_invalid_json_shapes_block_every_target(store_file: Path, payload: str) -> None:
    store_file.write_text(payload, encoding="utf-8")
    hit = ExclusionsList().blocking("AnyRepo", issue=7, paths=["src/x.py"])
    assert hit is not None, "a non-list store or non-object entry must fail closed, not dispatch"
    assert hit.id == STORE_UNREADABLE_ID


@pytest.mark.unit
@pytest.mark.parametrize("payload", INVALID_SHAPE_PAYLOADS)
def test_invalid_json_shapes_refuse_rewrite(store_file: Path, payload: str) -> None:
    store_file.write_text(payload, encoding="utf-8")
    lst = ExclusionsList()
    with pytest.raises(ExclusionsStoreUnreadable):
        lst.add({"repo": "T", "owner": "o", "reason": "r"})
    assert store_file.read_text(encoding="utf-8") == payload, "invalid store must be preserved for repair"


@pytest.mark.unit
@pytest.mark.parametrize("payload", ["null", "5", json.dumps({"exclusions": [None]})])
def test_write_routes_return_503_on_invalid_shapes(
    store_file: Path, payload: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from identity import Principal, require_scope
    from routers import staff_exclusions

    op = Principal(id="op", type="human", name="Op", roles=["operator"], scopes=["staff.read", "staff.holds.write"])
    monkeypatch.setattr(staff_exclusions, "record_audit", lambda **kw: 0)
    app = FastAPI()
    app.include_router(staff_exclusions.router, prefix="/api/staff")
    app.dependency_overrides[require_scope("staff.read")] = lambda: op
    app.dependency_overrides[require_scope("staff.holds.write")] = lambda: op
    store_file.write_text(payload, encoding="utf-8")
    with TestClient(app) as c:
        hdr = {"X-Requested-With": "XMLHttpRequest"}
        post = c.post("/api/staff/exclusions", json={"repo": "T", "owner": "o", "reason": "r"}, headers=hdr)
        delete = c.delete("/api/staff/exclusions/excl-x", headers=hdr)
    assert post.status_code == 503, post.text
    assert delete.status_code == 503, delete.text


def _symlink_or_skip(target: Path, link: Path) -> None:
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError):  # Windows without Developer Mode/privileges
        pytest.skip(f"symlink creation not permitted on this host: {target} -> {link}")


@pytest.mark.unit
def test_dangling_symlink_store_fails_closed(store_file: Path) -> None:
    # Path.exists() swallows the ENOENT of a broken link, so the missing-file
    # return used to wave dispatch through a store that merely cannot resolve.
    _symlink_or_skip(store_file.parent / "no-such-target.json", store_file)
    assert not store_file.exists()
    hit = ExclusionsList().blocking("AnyRepo", issue=7)
    assert hit is not None, "a dangling symlink at the store path must fail closed"
    assert hit.id == STORE_UNREADABLE_ID


@pytest.mark.unit
def test_symlink_loop_store_fails_closed(store_file: Path) -> None:
    # A self-referencing link: exists() swallows the ELOOP and reports missing.
    _symlink_or_skip(store_file, store_file)
    hit = ExclusionsList().blocking("AnyRepo", issue=7)
    assert hit is not None, "a symlink loop at the store path must fail closed"
    assert hit.id == STORE_UNREADABLE_ID


@pytest.mark.unit
def test_lstat_permission_error_fails_closed(store_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # review-advisory stat_eacces_escapes_load_strict: a permission error while
    # probing the path must surface as the synthetic refusal, never a raw OSError.
    store_file.write_text(json.dumps({"exclusions": []}), encoding="utf-8")

    def _boom(*_a: object, **_k: object) -> os.stat_result:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "lstat", _boom)
    hit = ExclusionsList().blocking("AnyRepo", issue=7)
    assert hit is not None
    assert hit.id == STORE_UNREADABLE_ID
