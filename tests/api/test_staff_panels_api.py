"""API tests for expert panels (#1634, epic #1633).

- POST /api/v1/staff/panels creates a ``kind="panel"`` thread and runs the panel in the background.
- The cost guard reuses ``group_cost_guard_threshold_exceeded`` and is bypassed by ``confirm_cost``.
- GET /api/v1/staff/panels lists recent panel threads with compact status (#3313).
- GET /api/v1/staff/panels/{id} returns turns, stances, consensus and synthesis; 404 for other threads.
- GET /api/v1/staff/panels/{id}/digest returns a compact verdict capped at 4 KB (#3313).
- POST /api/v1/staff/panels accepts ``refs: [repo#n]``; RD fetches each issue/PR's own
  facts and prepends them to the topic rather than the caller pasting them in (#3313).
- Posting into a panel thread is a 409; a panel thread is never created through POST /threads.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import gh_client
import pytest
from fastapi.testclient import TestClient
from identity import Principal, require_principal, require_scope
from routers import staff_panels
from server import app
from staff.conversations import get_conversation_store, reset_conversation_store
from staff.panel import PanelSpeaker, TurnOutcome
from staff.panel_models import PanelCreateRequest
from staff.thread_bus import reset_thread_bus

TEST_OPERATOR = Principal(
    id="operator-user", type="human", name="Operator", roles=["operator"], scopes=["staff.chat", "staff.read"]
)
BODY: dict[str, Any] = {
    "topic": "Is a 1-D lumped model good enough for the heater?",
    "experts": [
        {"name": "Ada", "perspective": "numerical methods"},
        {"name": "Brook", "perspective": "experimental physics"},
        {"name": "Cy", "perspective": "operations"},
    ],
    "rounds": 2,
    "confirm_cost": True,
}


async def agreeing_runner(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
    if speaker.name == "Moderator":
        return TurnOutcome(ok=True, text="**Consensus:** yes, with a validation run.")
    return TurnOutcome(ok=True, text=f"{speaker.name}: fine.\nSTANCE: agree\nPOSITION: good enough")


@pytest.fixture(autouse=True)
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("STAFF_RUNS_DB", str(tmp_path / "staff_runs.sqlite3"))
    monkeypatch.setenv("STAFF_KNOWLEDGE_DIR", str(tmp_path / "knowledge"))
    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: agreeing_runner)
    reset_conversation_store()
    reset_thread_bus()
    app.dependency_overrides[require_principal] = lambda: TEST_OPERATOR
    app.dependency_overrides[require_scope("staff.chat")] = lambda: TEST_OPERATOR
    app.dependency_overrides[require_scope("staff.read")] = lambda: TEST_OPERATOR
    yield
    app.dependency_overrides.clear()
    reset_conversation_store()
    reset_thread_bus()


@pytest.fixture
def client() -> TestClient:
    return TestClient(app, headers={"X-Requested-With": "XMLHttpRequest"}, raise_server_exceptions=False)


def _wait_done(client: TestClient, thread_id: str) -> dict[str, Any]:
    for _ in range(100):
        res = client.get(f"/api/v1/staff/panels/{thread_id}")
        assert res.status_code == 200, res.text
        if res.json()["status"] != "running":
            return res.json()
        time.sleep(0.05)
    raise AssertionError("panel never finished")


@pytest.mark.unit
def test_a_panel_runs_to_a_synthesis(client: TestClient) -> None:
    res = client.post("/api/v1/staff/panels", json=BODY)
    assert res.status_code == 202, res.text
    data = res.json()
    assert data["thread"]["kind"] == "panel"
    assert data["estimate"]["total_cost_usd"] > 0

    result = _wait_done(client, data["thread"]["id"])
    assert result["status"] == "complete" and result["consensus"] is True and result["rounds_used"] == 1
    assert [t["expert"] for t in result["turns"]] == ["Ada", "Brook", "Cy"]
    assert result["synthesis"].startswith("**Consensus:**")


def test_api_accepts_preload_options_and_returns_persisted_snapshot(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from staff import panel

    seen = []

    def preload(request: PanelCreateRequest) -> str:
        seen.append(request)
        return "## Codebase & Architecture Context (Cited)\nReference fixture"

    monkeypatch.setattr(panel, "_preload_codebase_context", preload)
    response = client.post("/api/v1/staff/panels", json={**BODY, "repos": ["AffineDrift"], "preload_codebase": True})
    assert response.status_code == 202
    assert seen[0].repos == ["AffineDrift"] and seen[0].pack_id == "cartographer"
    assert response.json()["thread"]["meta"]["panel"]["codebase_context"].endswith("Reference fixture")


@pytest.mark.unit
def test_the_cost_guard_needs_confirmation(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROUP_COST_GUARD_THRESHOLD_USD", "0.0001")
    res = client.post("/api/v1/staff/panels", json={**BODY, "confirm_cost": False})
    assert res.status_code == 400
    err = res.json()
    detail = err.get("error") or err.get("detail") or {}  # the app's error envelope renames "detail"
    assert detail["code"] == "group_cost_guard_threshold_exceeded" and "confirm_cost" in detail["message"]
    assert get_conversation_store().list_threads() == []
    assert client.post("/api/v1/staff/panels", json=BODY).status_code == 202


@pytest.mark.unit
def test_an_unverified_subscription_policy_rejects_before_any_thread_is_created(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4223: the panel thread is never created when the opt-in policy's seat check fails."""
    monkeypatch.setattr(
        staff_panels,
        "verify_panel_subscriptions",
        lambda _body: [{"seat": "Brook", "provider": "claude", "reason": "no Claude auth.json"}],
    )
    res = client.post("/api/v1/staff/panels", json={**BODY, "require_verified_subscription": True})
    assert res.status_code == 403, res.text
    err = res.json()
    detail = err.get("error") or err.get("detail") or {}
    assert detail["code"] == "subscription_unverified"
    assert "Brook" in detail["message"] and "claude" in detail["message"]
    assert get_conversation_store().list_threads() == []


@pytest.mark.unit
def test_the_subscription_policy_is_opt_in_and_does_not_affect_ordinary_panels(client: TestClient) -> None:
    res = client.post("/api/v1/staff/panels", json=BODY)
    assert res.status_code == 202, res.text


@pytest.mark.unit
@pytest.mark.parametrize(
    "patch",
    [{"experts": BODY["experts"][:2]}, {"rounds": 9}, {"topic": ""}, {"mode": "shouting"}, {"extra": 1}],
)
def test_bad_panels_are_422(client: TestClient, patch: dict[str, Any]) -> None:
    assert client.post("/api/v1/staff/panels", json={**BODY, **patch}).status_code == 422


@pytest.mark.unit
def test_too_many_running_panels_is_429(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(staff_panels, "active_panel_count", lambda: 2)
    assert client.post("/api/v1/staff/panels", json=BODY).status_code == 429


@pytest.mark.unit
def test_list_panels_returns_recent_panel_threads(client: TestClient) -> None:
    empty = client.get("/api/v1/staff/panels")
    assert empty.status_code == 200, empty.text
    assert empty.json()["items"] == []

    started = client.post("/api/v1/staff/panels", json=BODY)
    assert started.status_code == 202, started.text
    thread_id = started.json()["thread"]["id"]

    running = client.get("/api/v1/staff/panels")
    assert running.status_code == 200
    items = running.json()["items"]
    assert len(items) == 1
    row = items[0]
    assert row["thread_id"] == thread_id
    assert row["status"] in {"running", "complete"}
    assert row["mode"] == "debate"
    assert row["rounds"] == BODY["rounds"]
    assert "created_at" in row and "updated_at" in row

    if row["status"] == "running":
        assert row["consensus"] is False
        _wait_done(client, thread_id)

    done = client.get("/api/v1/staff/panels").json()["items"][0]
    assert done["status"] == "complete" and done["consensus"] is True and done["rounds_used"] == 1

    chat = get_conversation_store().create_thread(title="not a panel", kind="direct")
    listed_ids = {item["thread_id"] for item in client.get("/api/v1/staff/panels").json()["items"]}
    assert thread_id in listed_ids and chat.id not in listed_ids


@pytest.mark.unit
def test_presets_list(client: TestClient) -> None:
    res = client.get("/api/v1/staff/panels/presets")
    assert res.status_code == 200
    presets = res.json()["presets"]
    assert presets and all(3 <= len(p["experts"]) <= 4 for p in presets)
    assert "claude" in res.json()["providers"]


@pytest.mark.unit
def test_presets_leave_out_providers_switched_off_on_this_node(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "gemini")
    providers = client.get("/api/v1/staff/panels/presets").json()["providers"]
    assert "gemini" not in providers
    assert "claude" in providers


def _codex_expert() -> dict[str, Any]:
    seat = {**BODY["experts"][0], "provider": "codex", "model": "gpt-6.2-astra"}
    return {**BODY, "experts": [seat, *BODY["experts"][1:]]}


def _codex_moderator() -> dict[str, Any]:
    return {**BODY, "moderator_provider": "codex"}


@pytest.mark.unit
@pytest.mark.parametrize("make_body", [_codex_expert, _codex_moderator], ids=["expert", "moderator"])
def test_a_disabled_provider_seat_starts_and_speaks_on_a_live_provider(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, make_body: Any
) -> None:
    """#4944: with codex off, the panel starts (202) and the pinned seat is recorded on claude or antigravity."""
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "codex")
    seen: list[tuple[str, str]] = []

    async def recording_runner(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        seen.append((speaker.name, speaker.provider))
        return await agreeing_runner(speaker, prompt, thread_id, message_id)

    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: recording_runner)
    res = client.post("/api/v1/staff/panels", json=make_body())
    assert res.status_code == 202, res.text
    result = _wait_done(client, res.json()["thread"]["id"])
    assert result["status"] == "complete"
    assert seen and all(provider != "codex" for _, provider in seen)
    assert {provider for _, provider in seen} <= {"claude", "antigravity"}


@pytest.mark.unit
@pytest.mark.parametrize("make_body", [_codex_expert, _codex_moderator], ids=["expert", "moderator"])
def test_a_disabled_provider_still_rejects_a_verified_subscription_panel(
    client: TestClient, monkeypatch: pytest.MonkeyPatch, make_body: Any
) -> None:
    """#4223 x #4944: the opt-in no-substitution path keeps rejecting disabled seats, like unknown ones."""
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "codex")
    res = client.post("/api/v1/staff/panels", json={**make_body(), "require_verified_subscription": True})
    assert res.status_code == 422, res.text
    assert "disabled on this node" in res.text
    assert get_conversation_store().list_threads() == []


@pytest.mark.unit
def test_a_provider_without_read_only_chat_mode_is_still_422(client: TestClient) -> None:
    experts = [{**BODY["experts"][0], "provider": "no-such-cli"}, *BODY["experts"][1:]]
    res = client.post("/api/v1/staff/panels", json={**BODY, "experts": experts})
    assert res.status_code == 422, res.text
    assert "no read-only chat mode" in res.text


@pytest.mark.unit
def test_a_non_panel_thread_is_404(client: TestClient) -> None:
    thread = get_conversation_store().create_thread(title="chat", kind="direct")
    assert client.get(f"/api/v1/staff/panels/{thread.id}").status_code == 404
    assert client.get("/api/v1/staff/panels/th_missing").status_code == 404


@pytest.mark.unit
def test_digest_is_404_for_a_non_panel_thread(client: TestClient) -> None:
    thread = get_conversation_store().create_thread(title="chat", kind="direct")
    assert client.get(f"/api/v1/staff/panels/{thread.id}/digest").status_code == 404
    assert client.get("/api/v1/staff/panels/th_missing/digest").status_code == 404


@pytest.mark.unit
def test_digest_carries_the_verdict_without_the_turn_transcript(client: TestClient) -> None:
    started = client.post("/api/v1/staff/panels", json=BODY)
    thread_id = started.json()["thread"]["id"]
    full = _wait_done(client, thread_id)

    digest = client.get(f"/api/v1/staff/panels/{thread_id}/digest")
    assert digest.status_code == 200, digest.text
    body = digest.json()
    assert body["thread_id"] == thread_id
    assert body["status"] == full["status"] == "complete"
    assert body["consensus"] == full["consensus"] is True
    assert body["rounds_used"] == full["rounds_used"]
    assert body["tally"] == full["tally"]
    assert body["quorum_met"] == full["quorum_met"]
    assert body["synthesis"] == full["synthesis"]
    assert body["truncated"] is False
    assert "turns" not in body and "experts" not in body


@pytest.mark.unit
def test_digest_truncates_a_long_synthesis_to_stay_under_4kb(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def verbose_runner(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        if speaker.name == "Moderator":
            return TurnOutcome(ok=True, text="**Consensus:** " + "x" * 10_000)
        return await agreeing_runner(speaker, prompt, thread_id, message_id)

    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: verbose_runner)
    started = client.post("/api/v1/staff/panels", json=BODY)
    thread_id = started.json()["thread"]["id"]
    _wait_done(client, thread_id)

    digest = client.get(f"/api/v1/staff/panels/{thread_id}/digest")
    assert digest.status_code == 200
    assert len(digest.content) <= 4096
    body = digest.json()
    assert body["truncated"] is True
    assert body["synthesis"].endswith("…")


@pytest.mark.unit
def test_posting_into_a_panel_is_409_and_panels_are_not_made_through_threads(client: TestClient) -> None:
    thread_id = client.post("/api/v1/staff/panels", json=BODY).json()["thread"]["id"]
    _wait_done(client, thread_id)
    res = client.post(
        f"/api/v1/staff/threads/{thread_id}/messages",
        json={"body": "one more thing"},
        headers={"Idempotency-Key": "k-1"},
    )
    assert res.status_code == 409 and "panel" in res.text
    assert client.post("/api/v1/staff/threads", json={"kind": "panel"}).status_code == 422


@pytest.mark.unit
@pytest.mark.parametrize("model", ["--dangerously-skip-permissions", "x; rm -rf /", "a b"])
def test_a_hostile_seat_model_is_422_naming_the_seat(client: TestClient, model: str) -> None:
    experts = [{**BODY["experts"][0], "model": model}, *BODY["experts"][1:]]
    res = client.post("/api/v1/staff/panels", json={**BODY, "experts": experts})
    assert res.status_code == 422, res.text
    assert "Ada" in res.text and get_conversation_store().list_threads() == []


@pytest.mark.unit
def test_the_panel_state_exposes_tally_and_quorum(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    async def flaky(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        if speaker.name == "Cy":
            return TurnOutcome(ok=False, error="boom")
        return await agreeing_runner(speaker, prompt, thread_id, message_id)

    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: flaky)
    res = client.post("/api/v1/staff/panels", json=BODY)
    result = _wait_done(client, res.json()["thread"]["id"])
    assert result["tally"] == {"participated": 2, "abstained": 1}
    assert result["abstentions"] == [{"expert": "Cy", "reason": "boom"}]
    assert result["quorum_met"] is True and result["status"] == "complete"


def _presets_by_id(client: TestClient) -> dict[str, Any]:
    return {p["id"]: p for p in client.get("/api/v1/staff/panels/presets").json()["presets"]}


@pytest.mark.unit
def test_fleet_decision_preset_pins_a_provider_and_model_per_seat(client: TestClient) -> None:
    presets = _presets_by_id(client)
    seats = {e["name"]: e for e in presets["fleet-decision"]["experts"]}
    assert presets["fleet-decision"]["title"] == "Fleet decision panel (Neon / Astra / Fable)"
    assert (seats["Neon"]["provider"], seats["Neon"]["model"]) == ("antigravity", "gemini-4-neon")
    assert (seats["Astra"]["provider"], seats["Astra"]["model"]) == ("codex", "gpt-6.2-astra")
    assert (seats["Fable"]["provider"], seats["Fable"]["model"]) == ("claude", "claude-fable-5-2")
    assert all(e["available"] for e in seats.values())
    # Older presets stay valid: provider defaults to claude, model is null.
    assert presets["science"]["experts"][0]["provider"] == "claude"
    assert presets["science"]["experts"][0]["model"] is None


@pytest.mark.unit
def test_a_disabled_provider_marks_its_seat_unavailable_without_swapping_it(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("STAFF_DISABLED_PROVIDERS", "antigravity")
    seats = {e["name"]: e for e in _presets_by_id(client)["fleet-decision"]["experts"]}
    assert seats["Neon"]["available"] is False
    assert seats["Neon"]["provider"] == "antigravity"  # visible, not silently replaced
    assert seats["Astra"]["available"] is True and seats["Fable"]["available"] is True


@pytest.mark.unit
def test_the_fleet_decision_experts_are_a_valid_panel_request(client: TestClient) -> None:
    keys = ("name", "perspective", "provider", "model")
    experts = [{k: e[k] for k in keys} for e in _presets_by_id(client)["fleet-decision"]["experts"]]
    res = client.post("/api/v1/staff/panels", json={**BODY, "experts": experts})
    assert res.status_code == 202, res.text


def _issue(number: int, title: str, body: str = "facts from GitHub") -> dict[str, Any]:
    return {
        "number": number,
        "title": title,
        "state": "open",
        "html_url": f"https://github.com/D-sorganization/Runner_Dashboard/issues/{number}",
        "body": body,
    }


@pytest.mark.unit
def test_refs_has_rd_fetch_facts_and_prepend_them_to_every_seat_prompt(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_prompts: list[str] = []

    async def capturing_runner(speaker: PanelSpeaker, prompt: str, thread_id: str, message_id: str) -> TurnOutcome:
        seen_prompts.append(prompt)
        return await agreeing_runner(speaker, prompt, thread_id, message_id)

    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: capturing_runner)
    with patch.object(gh_client, "get", AsyncMock(return_value=_issue(3313, "feat(panels): refs"))) as get:
        res = client.post("/api/v1/staff/panels", json={**BODY, "refs": ["Runner_Dashboard#3313"]})
    get.assert_awaited_once_with("/repos/D-sorganization/Runner_Dashboard/issues/3313")
    assert res.status_code == 202, res.text
    _wait_done(client, res.json()["thread"]["id"])
    assert seen_prompts, "no seat ran"
    assert all("feat(panels): refs" in p and "facts from GitHub" in p for p in seen_prompts)


@pytest.mark.unit
def test_refs_default_title_uses_the_original_topic_not_the_fetched_facts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(staff_panels, "_turn_runner", lambda: agreeing_runner)
    with patch.object(gh_client, "get", AsyncMock(return_value=_issue(3313, "feat(panels): refs"))):
        res = client.post("/api/v1/staff/panels", json={**BODY, "refs": ["Runner_Dashboard#3313"]})
    assert res.json()["thread"]["title"] == f"Panel: {BODY['topic'][:80]}"


@pytest.mark.unit
def test_a_ref_github_has_no_issue_or_pr_for_is_400_not_500(client: TestClient) -> None:
    with patch.object(gh_client, "get", AsyncMock(side_effect=gh_client.GhNotFound("/repos/x/issues/999999"))):
        res = client.post("/api/v1/staff/panels", json={**BODY, "refs": ["Runner_Dashboard#999999"]})
    assert res.status_code == 400, res.text
    assert get_conversation_store().list_threads() == []


@pytest.mark.unit
def test_github_unavailable_while_fetching_a_ref_is_503(client: TestClient) -> None:
    with patch.object(gh_client, "get", AsyncMock(side_effect=gh_client.GhServerError(500, "/x", "boom"))):
        res = client.post("/api/v1/staff/panels", json={**BODY, "refs": ["Runner_Dashboard#3313"]})
    assert res.status_code == 503, res.text
    assert get_conversation_store().list_threads() == []


@pytest.mark.unit
def test_a_malformed_ref_is_422_before_any_github_call(client: TestClient) -> None:
    with patch.object(gh_client, "get", AsyncMock()) as get:
        res = client.post("/api/v1/staff/panels", json={**BODY, "refs": ["not-a-ref"]})
    assert res.status_code == 422, res.text
    get.assert_not_awaited()


@pytest.mark.unit
def test_panel_images_api(client: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STAFF_PANEL_IMAGE_DIR", str(tmp_path))
    path = tmp_path / "private.png"
    payload = {**BODY, "images": [str(path)]}
    url = "/api/v1/staff/panels"
    assert client.post(url, json=payload).status_code == 422
    path.write_bytes((Path(__file__).parents[2] / "frontend/public/icons/icon-180.png").read_bytes())
    response = client.post(url, json=payload)
    assert response.status_code == 202
    assert path.name not in response.text
    result = _wait_done(client, response.json()["thread"]["id"])
    assert [turn["image_status"] for turn in result["turns"]] == ["attached"] * 3
