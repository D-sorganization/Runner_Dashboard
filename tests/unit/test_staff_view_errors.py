"""Response shaping and error translation with synthetic callers and in-memory doubles."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from unittest.mock import AsyncMock, Mock, patch, sentinel

import pytest
from fastapi import HTTPException, Request, Response
from identity import Principal
from pydantic import ValidationError
from routers import fleet_friction as friction
from routers import staff_avatars as avatars
from routers import staff_export as export
from routers import staff_routing as routing
from staff.conversation_models import ConversationStoreStatus, ConversationsUnavailableError
from staff.presentation_prefs import PreferencesConflictError, PreferencesValidationError, PresentationPreferences
from staff.router_models import RoutingFeedbackRecord

pytestmark = pytest.mark.unit
CALLER = Principal(id="sample", type="human", name="Sample")


async def test_friction_patch_keeps_empty_string_but_drops_null_and_unset_fields() -> None:
    body = friction.FrictionUpdate(fix="", repo=None, status="waiting")
    with patch.object(friction.store, "update_friction", side_effect=friction.store.NotFoundError("F9")) as update:
        with pytest.raises(HTTPException) as error:
            await friction.update_friction("F9", body, CALLER)
    update.assert_called_once_with("F9", {"fix": "", "status": "waiting"})
    assert (error.value.status_code, error.value.detail) == (404, "not found: F9")


def test_owner_question_rejects_invalid_issue_and_too_many_options() -> None:
    with pytest.raises(ValidationError) as error:
        friction.QuestionCreate(question="Which format?", issue=0, options=["option"] * 21)
    assert {e["loc"] for e in error.value.errors()} == {("issue",), ("options",)}


async def test_owner_question_list_passes_filters_and_counts_returned_rows() -> None:
    rows = [{"id": "Q2"}, {"id": "Q1"}]
    with patch.object(friction.store, "list_questions", return_value=rows) as listing:
        result = await friction.list_owner_questions(status="open", limit=3, _peer="fixture")
    listing.assert_called_once_with(status="open", limit=3)
    assert result == {"items": rows, "count": 2}


@pytest.fixture
def mock_router(monkeypatch: pytest.MonkeyPatch) -> Mock:
    engine = Mock(spec=routing.BarbRouter)
    monkeypatch.setattr(routing, "_get_store_or_503", lambda: sentinel.store)
    monkeypatch.setattr(routing, "BarbRouter", lambda: engine)
    return engine


async def test_feedback_view_serializes_records_and_forwards_limit(mock_router: Mock) -> None:
    row = RoutingFeedbackRecord("fb1", "a", "b", "fixture", "topic", "sample", "2030-01-01T00:00:00Z")
    mock_router.list_routing_feedback.return_value = [row]
    result = await routing.list_routing_feedback(limit=4, caller=CALLER)
    mock_router.list_routing_feedback.assert_called_once_with(store=sentinel.store, limit=4)
    assert result == {"items": [row.to_dict()], "count": 1}


async def test_unavailable_handoff_preserves_explicit_zero_confidence(mock_router: Mock) -> None:
    mock_router.execute_handoff.side_effect = ConversationsUnavailableError("busy")
    body = routing.RoutingHandoffRequest(text="example", target_role="demo", confidence=0.0)
    with pytest.raises(HTTPException) as error:
        await routing.execute_handoff(body, CALLER)
    assert mock_router.execute_handoff.call_args.kwargs["decision"].confidence == 0.0
    assert (error.value.status_code, error.value.detail) == (503, "busy")


@pytest.mark.parametrize(
    ("exc", "status"),
    [(ValueError("missing"), 404), (ConversationsUnavailableError("busy"), 503), (RuntimeError("failure"), 500)],
)
async def test_override_maps_failures_to_distinct_statuses(mock_router: Mock, exc: Exception, status: int) -> None:
    mock_router.override_routing.side_effect = exc
    body = routing.RoutingOverrideRequest(handoff_message_id="m1", target_role="demo", reason="fixture")
    with pytest.raises(HTTPException) as error:
        await routing.override_routing(body, CALLER)
    assert error.value.status_code == status
    assert error.value.__cause__ is exc


@pytest.mark.parametrize(
    "endpoint", [export.export_thread, export.export_thread_markdown_endpoint, export.export_thread_json_endpoint]
)
async def test_export_aliases_treat_read_failure_as_unavailable(endpoint: Callable[..., Awaitable[Response]]) -> None:
    store = Mock(status=ConversationStoreStatus())
    store.get_thread.side_effect = ConversationsUnavailableError("offline")
    with patch.object(export, "get_conversation_store", return_value=store):
        with pytest.raises(HTTPException) as error:
            await endpoint("t1", caller=CALLER)
    assert (error.value.status_code, error.value.detail) == (503, "offline")
    store.list_messages.assert_not_called()


async def test_degraded_export_uses_default_banner_before_any_read() -> None:
    store = Mock(status=ConversationStoreStatus(available=False))
    with patch.object(export, "get_conversation_store", return_value=store):
        with pytest.raises(HTTPException) as error:
            await export.export_thread("t1", format="md", caller=CALLER)
    assert (error.value.status_code, error.value.detail) == (503, "Conversation store degraded")
    store.get_thread.assert_not_called()


@pytest.mark.parametrize("tail", [b"x", b"xy"])
async def test_avatar_stream_limit_applies_across_chunks_without_content_length(tail: bytes) -> None:
    first = b"a" * (avatars.MAX_AVATAR_BYTES - 1)
    receive = AsyncMock(
        side_effect=[
            {"type": "http.request", "body": first, "more_body": True},
            {"type": "http.request", "body": tail},
        ]
    )
    request = Request({"type": "http", "headers": []}, receive)
    if len(tail) == 1:
        assert await avatars._read_bounded_body(request) == first + tail
    else:
        with pytest.raises(HTTPException) as error:
            await avatars._read_bounded_body(request)
        assert error.value.status_code == 413


@pytest.mark.parametrize(
    ("exc", "status"), [(PreferencesConflictError(4), 409), (PreferencesValidationError("bad"), 422)]
)
async def test_failed_preference_save_leaves_avatar_and_other_overrides_intact(
    monkeypatch: pytest.MonkeyPatch, exc: Exception, status: int
) -> None:
    prefs = PresentationPreferences(CALLER.id, avatar_overrides={"a": "a.webp", "b": "b.webp"}, revision=3)
    settings, images = Mock(), Mock()
    settings.get.return_value = prefs
    settings.save.side_effect = exc
    monkeypatch.setattr(avatars, "load_roles", lambda: {"a": {}, "b": {}})
    monkeypatch.setattr(avatars, "get_presentation_prefs_store", lambda: settings)
    monkeypatch.setattr(avatars, "get_personal_avatar_store", lambda: images)
    with pytest.raises(HTTPException) as error:
        await avatars.reset_custom_avatar_v1("a", expected_revision=3, peer=CALLER)
    assert error.value.status_code == status
    assert settings.save.call_args.kwargs["expected_revision"] == 3
    assert settings.save.call_args.kwargs["avatar_overrides"] == {"b": "b.webp"}
    assert prefs.avatar_overrides == {"a": "a.webp", "b": "b.webp"}
    images.reset_avatar.assert_not_called()
