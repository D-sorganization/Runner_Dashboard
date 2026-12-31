"""Exercise the runner label routes with synthetic policy and workflow files."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from routers import label_guidance

pytestmark = pytest.mark.unit


@pytest.fixture
async def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(label_guidance, "_REPO_ROOT", tmp_path)
    monkeypatch.setattr(label_guidance, "_POLICY_PATH", tmp_path / "policy.json")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    app = FastAPI()
    app.include_router(label_guidance.router)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver/api/runners/") as http:
        yield http


def write_policy(root: Path, classes: object) -> None:
    policy = {"label_taxonomy": {"slow": {}}, "neutral_labels": ["linux"], "workflow_classes": classes}
    (root / "policy.json").write_text(json.dumps(policy), encoding="utf-8")


@pytest.mark.parametrize(
    "content",
    [b"jobs: [", b"[]", b"name: NoJobs", b"jobs: []", b"jobs: null", b"\xff", b"jobs: " + b"[" * 1200 + b"]" * 1200],
    ids=["syntax", "root-list", "missing-jobs", "jobs-list", "jobs-null", "encoding", "deep-nesting"],
)
async def test_unusable_workflow_makes_audit_incomplete(client: AsyncClient, tmp_path: Path, content: bytes) -> None:
    write_policy(tmp_path, {"build": {"workflows": ["broken.yml"]}})
    (tmp_path / ".github" / "workflows" / "broken.yml").write_bytes(content)

    response = await client.get("label-audit")
    assert response.status_code == 200
    audit = response.json()
    assert audit["ok"] is False
    assert any("audit incomplete" in error.lower() and "broken.yml" in error for error in audit["policy_errors"])
    assert audit["violations"] == audit["recommendations"] == []


async def test_audit_keeps_findings_from_other_workflows(client: AsyncClient, tmp_path: Path) -> None:
    write_policy(tmp_path, {"build": {"workflows": ["bad.yml", "next.yml"], "forbidden_labels": ["slow"]}})
    workflows = tmp_path / ".github" / "workflows"
    (workflows / "bad.yml").write_text("jobs: [", encoding="utf-8")
    (workflows / "next.yml").write_text("jobs: {compile: {runs-on: slow}}", encoding="utf-8")

    audit = (await client.get("label-audit")).json()
    assert any("bad.yml" in error for error in audit["policy_errors"])
    assert [(row["workflow"], row["job"]) for row in audit["violations"]] == [("next.yml", "compile")]


async def test_reusable_workflow_call_has_no_local_labels_to_audit(client: AsyncClient, tmp_path: Path) -> None:
    write_policy(tmp_path, {"build": {"workflows": ["caller.yml"]}})
    workflow = tmp_path / ".github" / "workflows" / "caller.yml"
    workflow.write_text("jobs: {call: {uses: ./.github/workflows/shared.yml}}", encoding="utf-8")

    audit = (await client.get("label-audit")).json()
    assert audit["ok"] is True
    assert audit["policy_errors"] == []


async def test_invalid_workflow_classes_preserve_guidance(client: AsyncClient, tmp_path: Path) -> None:
    write_policy(tmp_path, ["build"])
    response = await client.get("label-guidance")
    assert response.status_code == 200
    guidance = response.json()
    assert guidance["workflow_classes"] == {}
    assert guidance["neutral_labels"] == ["linux"]
    assert guidance["taxonomy"]["d-sorg-fleet-bulk"]["purpose"]


@pytest.mark.parametrize("classes", [["build"], [], None, False])
async def test_invalid_workflow_classes_fail_audit(client: AsyncClient, tmp_path: Path, classes: object) -> None:
    write_policy(tmp_path, classes)
    response = await client.get("label-audit")
    assert response.status_code == 200
    audit = response.json()
    assert audit["ok"] is False
    assert audit["policy_errors"] == ["workflow_classes must be a mapping"]
    assert audit["violations"] == audit["recommendations"] == []
