"""Hub serving-SHA report for /api/health and /api/staff/summary (#4919)."""

from __future__ import annotations

from serving_sha import hub_serving_status, summary_fields

HEAD = "a" * 40
OTHER = "b" * 40


def test_hub_serving_status_prefers_deployed_sha_and_matches_prefix() -> None:
    matched = hub_serving_status(deployed_sha=HEAD, origin_main_sha=HEAD[:12], env={})
    assert matched["serving_sha"] == HEAD
    assert matched["origin_main_sha"] == HEAD[:12]
    assert matched["serving_matches_origin_main"] is True

    drifted = hub_serving_status(deployed_sha=HEAD, origin_main_sha=OTHER, env={"DASHBOARD_GIT_SHA": OTHER})
    assert drifted["serving_sha"] == HEAD
    assert drifted["serving_matches_origin_main"] is False


def test_summary_fields_do_not_raise_when_origin_is_unknown() -> None:
    fields = summary_fields(env={})
    assert fields["serving_sha"] == "unknown"
    assert fields["serving_matches_origin_main"] is False
