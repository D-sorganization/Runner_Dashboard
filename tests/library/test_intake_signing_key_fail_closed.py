"""Vault-sensitive library intake fails closed without a signing key.

Expert Panel th_25f407b2adca issue #11 / GitHub #4850. The sealer must not fall
back to a hard-coded HMAC key.
"""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from identity import Principal
from library.intake import stage_intake_item
from routers import library as library_router
from routers import library_intake as intake_routes

_CANARY = b"OPENAI_API_KEY=sk-proj-CANARY9876543210SECRETKEYVALUE\n"  # pragma: allowlist secret
_BANNED_FALLBACK = "runner-dashboard-intake-hmac" + "-v1"


def test_non_vault_intake_still_stages_without_signing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    db_path = tmp_path / "library.sqlite"

    item = stage_intake_item(db_path, filename="notes.md", content=b"plain notes without secrets")

    assert item["status"] == "staged"
    assert item["sensitivity"] == "confidential_work"
    assert not str(item["sha256"]).startswith("hmac")


def test_vault_intake_refuses_to_seal_when_signing_key_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    db_path = tmp_path / "library.sqlite"

    with pytest.raises(RuntimeError, match="signing key"):
        stage_intake_item(db_path, filename="production-notes.txt", content=_CANARY)

    assert not db_path.exists()
    assert _BANNED_FALLBACK not in Path(stage_intake_item.__code__.co_filename).read_text(encoding="utf-8")


def test_vault_intake_refuses_whitespace_signing_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUB_FLEET_TOKEN", "   ")
    db_path = tmp_path / "library.sqlite"

    with pytest.raises(RuntimeError, match="signing key"):
        stage_intake_item(db_path, filename="production-notes.txt", content=_CANARY)

    assert not db_path.exists()


def test_http_vault_intake_fails_closed_for_authenticated_caller_without_signing_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fleet reader must not store a vault digest sealed with a fallback key."""
    monkeypatch.delenv("HUB_FLEET_TOKEN", raising=False)
    db_path = tmp_path / "library.sqlite"
    library_router.set_db_path(db_path)
    app = FastAPI()
    app.include_router(library_router.router)
    app.dependency_overrides[intake_routes.require_library_peer] = lambda: Principal(
        id="operator",
        type="human",
        name="Operator",
        roles=["operator"],
    )
    client = TestClient(app, raise_server_exceptions=False)
    payload = base64.b64encode(_CANARY).decode("ascii")

    response = client.post(
        "/api/v1/library/intake",
        json={"filename": "production-notes.txt", "content_base64": payload, "sensitivity": "public_reference"},
    )

    assert response.status_code == 503
    assert "hmac256:" not in response.text
    assert _CANARY not in response.content
    with sqlite3.connect(db_path) as conn:
        stored = conn.execute("SELECT COUNT(*) FROM library_intake").fetchone()
    assert stored is not None and stored[0] == 0
    assert not (db_path.parent / "chat_attachments").exists()
