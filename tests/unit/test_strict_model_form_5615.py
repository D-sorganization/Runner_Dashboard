"""The strict form a shared-login PASS needs, and two gate regressions (review 6574311484, #5615).

A ``d-sorggeneralagent[bot]`` PASS counts only when commits and the review name models as
``Model: <id>`` and one ``Reviewer model: <id>``, with ids from ``config/staff_model_tiers.json``.
Every other model-looking field holds. Provider-App approvals keep their own rules.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from scripts import automerge_guard
from shared_scripts import strict_model_form
from shared_scripts.model_families import UNMAPPED_FAMILY, author_families_or_refusal, families_in
from tests import test_automerge_guard as guard_fakes
from tests.unit import test_automerge_guard_admission_veto_4972 as veto_fakes
from tests.unit.test_automerge_guard_queue_hygiene_4784 import _QueueTimelineGh
from tests.unit.test_general_bot_exact_head_pass_5615 import (
    CLAUDE,
    CODEX,
    GENERAL,
    HEAD,
    MARKER,
    OLD,
    STRICT,
    Gate,
    Item,
    _body,
    _commit,
    _on_comments,
    _on_reviews,
    _post,
    _verdict,
)

pytestmark = pytest.mark.unit

LINE = "Reviewer model: grok-4.7-high"
CONFIG = Path(__file__).resolve().parents[2] / "config" / "staff_model_tiers.json"


@pytest.fixture(params=[_on_comments, _on_reviews], ids=["comments", "reviews"])
def gate(request: pytest.FixtureRequest) -> Gate:
    """Return True when the guard records an exact-head PASS."""
    return request.param  # type: ignore[no-any-return]


def _reviewed(line: str, model: str = "grok-4.7-high") -> Item:
    return _post(_body(MARKER.replace("grok-4.7-high", model)).replace(LINE, line))


def _claude(extra: str = "") -> Item:
    body = _body(MARKER.replace("grok-4.7-high", "claude-opus-5-6"), extra=extra)
    return _post(body.replace(LINE, "Reviewer model: claude-opus-5-6"), CLAUDE)


# --- 1. The strict form counts -------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    ["grok-4.7-high", "grok/grok-4.7-low", "cursor-agent/composer-2.5", "composer-2.5", "anthropic-api/sonnet", "opus"],
)
def test_strict_review_counts_with_a_bare_or_qualified_id(gate: Gate, model: str) -> None:
    assert gate([_commit()], _reviewed(f"Reviewer model: {model}", model))


@pytest.mark.parametrize(
    "trailers",
    [
        "Model: gpt-6-luna",
        "Model: codex/gpt-6-luna",
        "Model: anthropic-api/sonnet",
        "Model: gemini-2.5-pro\nModel: qwen/qwen3.8-max",
        "Agent-Id: codex-desk\nModel: gpt-6-luna\n\nCo-Authored-By: Sam Lee <sam@example.com>",
    ],
)
def test_strict_commit_trailers_count(gate: Gate, trailers: str) -> None:
    assert gate([_commit(trailers, sha=OLD), _commit()], _post(_body()))


@pytest.mark.parametrize("model", ["cursor-agent/composer-2.5", "composer-2.5", "cursor-agent/grok-4.7-high"])
def test_strict_ids_keep_their_family(gate: Gate, model: str) -> None:
    assert not gate([_commit(f"Model: {model}")], _reviewed(f"Reviewer model: {model}", model))


# --- 2. Every other model-looking field holds the general-bot PASS only --------------

OTHER_FORMS = [
    "{key}: `{id}`",
    "{key}:{id}",
    "{key}:  {id}",
    "{key}: {id} ",
    "{key}: {id}.",
    "{key} : {id}",
    "**{key}:** {id}",
    "- {key}: {id}",
    " {key}: {id}",
    "\t{key}: {id}",
    "> {key}: {id}",
    "## {key}: {id}",
    "{key} = {id}",
    "{key} \u2014 {id}",
    "{key} - {id}",
    "| {key} | {id} |",
    "{key}\n{id}",
    "{key}:\n{id}",
    "{key}: {id}\n  high",
    "{key}: {id}, {key}: {id}",
    "{key}: {id} | Lane: desk",
    "<!-- {key}: {id} -->",
    "{key}<!-- x -->: {id}",
    "Mo<!-- -->del: {id}",
    "```\n{key}: {id}\n```",
    "{key} id: {id}",
    "{key} used for this work: {id}",
    "{key}s: {id}",
    "AI {key}: {id}",
    "The trailer is {key}: {id}",
]


@pytest.mark.parametrize("form", [form for form in OTHER_FORMS if "```" not in form])  # Git has no fences.
def test_other_commit_field_holds(gate: Gate, form: str) -> None:
    field = form.format(key="Model", id="subq-snap-1.3")
    for message in (field, f"{STRICT}\n\n{field}"):
        assert not gate([_commit(message, sha=OLD), _commit()], _post(_body()))


@pytest.mark.parametrize("form", [*OTHER_FORMS, "{key} is {id}"])
def test_other_review_field_holds(gate: Gate, form: str) -> None:
    field = form.format(key="Reviewer model", id="grok-4.7-high")
    assert not gate([_commit()], _reviewed(field))
    assert not gate([_commit()], _reviewed(f"{LINE}\n\n{field}"))


@pytest.mark.parametrize(
    "line",
    ["", f"{LINE}\n{LINE}", "Model: grok-4.7-high", "reviewer model: grok-4.7-high", "Reviewer Model: grok-4.7-high"],
    ids=["none", "two", "commit-key", "lowercase", "title-case"],
)
def test_review_needs_exactly_one_reviewer_line(gate: Gate, line: str) -> None:
    assert not gate([_commit()], _reviewed(line))


@pytest.mark.parametrize("name", ["grok", "grok-4.7", "GROK-4.7-HIGH", "x-ai/grok-4.7-high", "codex/grok-4.7-high"])
def test_id_outside_the_configured_list_holds(gate: Gate, name: str) -> None:
    assert not gate([_commit()], _reviewed(f"Reviewer model: {name}"))
    assert not gate([_commit(f"Model: {name}")], _reviewed("Reviewer model: opus", "opus"))


def test_configured_id_of_no_known_family_still_holds(gate: Gate, monkeypatch: Any, tmp_path: Path) -> None:
    path = tmp_path / "tiers.json"
    table = {"ollama": "mystery-9000", "grok": "grok-4.7-high"}
    path.write_text(json.dumps({"models_by_tier": {"routine": table}}), encoding="utf-8")
    monkeypatch.setattr(strict_model_form, "_CONFIG_PATH", path)
    commits = [_commit("Co-Authored-By: Muse <muse@example.com>")]
    assert "mystery-9000" in strict_model_form.configured_model_ids()
    assert gate(commits, _post(_body()))
    assert not gate(commits, _reviewed("Reviewer model: mystery-9000", "mystery-9000"))


def test_every_configured_id_names_a_family() -> None:
    """A tier model the guard cannot family would hold every pull it commits to (#5653)."""
    ids = strict_model_form.configured_model_ids()
    assert ids
    assert sorted(model for model in ids if UNMAPPED_FAMILY in families_in(model)) == []


@pytest.mark.parametrize(
    "model", ["glm-5.3-flash:cloud", "ollama/glm-5.3-flash:cloud", "z-ai/glm-5.3", "zhipu/glm-5.3"]
)
def test_glm_commit_accepts_a_provider_app_approval(gate: Gate, model: str) -> None:
    commits = [_commit(f"Model: {model}")]
    assert families_in(model) == {"zhipu"}
    assert author_families_or_refusal(commits)[1] == ""
    assert gate(commits, _claude())


@pytest.mark.parametrize("model", ["z-ai/mystery-9000", "zhipu/mystery-9000", "z-ai"])
def test_a_zhipu_maker_vouches_for_no_model(model: str) -> None:
    assert families_in(model) == {UNMAPPED_FAMILY}


@pytest.mark.parametrize("form", ["- **Model:** `subq-snap-1.3`", "Model: muse-ember-1.1", "Model: agy/gemini-4"])
def test_provider_app_approval_needs_no_strict_form(gate: Gate, form: str) -> None:
    assert gate([_commit(form)], _claude("- **Reviewer model:** `claude-opus-5-6` | Lane: desk"))


def test_loose_commit_field_still_feeds_the_author_families() -> None:
    families, refusal = author_families_or_refusal(
        [_commit("- **Model:** `grok-4.7` \nCo-Authored-By: Claude <a@b.c>")]
    )
    assert refusal == ""
    assert {"xai", "anthropic"} <= families


@pytest.mark.parametrize(
    "prose", ["Fix the parser; no model change.", "fix(models): keep ids", "It remodels the page."]
)
def test_prose_that_names_no_field_still_counts(gate: Gate, prose: str) -> None:
    assert gate([_commit(f"{prose}\n\n{STRICT}")], _post(_body(extra=f"\r\n{prose}")))


# --- 3. The ids come from the config file, in one place ------------------------------


def test_configured_ids_are_the_tier_table() -> None:
    expected: set[str] = set()
    for providers in json.loads(CONFIG.read_text(encoding="utf-8"))["models_by_tier"].values():
        for provider, model in providers.items():
            expected |= {model, f"{provider}/{model}"}
    assert strict_model_form.configured_model_ids() == expected


@pytest.mark.parametrize("text", [None, "{", "[]", '{"models_by_tier": []}', '{"models_by_tier": {"routine": 1}}'])
def test_unreadable_config_holds(gate: Gate, monkeypatch: Any, tmp_path: Path, text: str | None) -> None:
    path = tmp_path / "tiers.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")
    assert gate([_commit()], _post(_body()))
    monkeypatch.setattr(strict_model_form, "_CONFIG_PATH", path)
    assert strict_model_form.configured_model_ids() == frozenset()
    assert not gate([_commit()], _post(_body()))
    assert gate([_commit()], _claude())


@pytest.mark.parametrize(
    "text",
    ["model(" * 11000, "model " * 11000, "<!--" * 16000, "model" + " -" * 32000, "a|" * 32000],
    ids=["paren", "space", "comment", "dash", "pipe"],  # Windows caps PYTEST_CURRENT_TEST at 32767.
)
def test_strict_scan_is_linear_in_hostile_text(text: str) -> None:
    start = time.perf_counter()
    strict_model_form.commit_models_are_strict([text])
    strict_model_form.review_model_is_strict(text, text)
    assert time.perf_counter() - start < 5


# --- 4. A review is bound to the commit it was filed at (finding 2) ------------------


def _filed(body: str, commit_id: str | None, login: str = CLAUDE, state: str = "COMMENTED") -> Item:
    return _post(body, login, 7, state) | {"commit_id": commit_id}


def _passes_beside(review: Item) -> list[bool]:
    """Whether a general-bot PASS filed as a comment, then as a review, survives ``review``."""
    commits = [_commit(sha=OLD), _commit()]
    approval = _post(_body(), state="APPROVED")
    return [
        bool(_verdict(commits, [_post(_body())], [review]).pass_head_sha),
        bool(_verdict(commits, [], [review, approval]).pass_head_sha),
    ]


@pytest.mark.parametrize("login", [CLAUDE, CODEX, GENERAL, "dieterolson"])
@pytest.mark.parametrize("body", ["Verdict: FIX-NEEDED", f"Verdict: FIX-NEEDED\n\nReviewed {OLD}."])
def test_unbound_objection_in_an_old_review_does_not_hold_the_new_head(login: str, body: str) -> None:
    assert _passes_beside(_filed(body, OLD, login)) == [True, True]


@pytest.mark.parametrize("body", ["Verdict: FIX-NEEDED", f"FIX-NEEDED @{HEAD}", "Needs work."])
def test_dismissed_review_does_not_hold(body: str) -> None:
    for commit_id in (HEAD, OLD, None):
        assert _passes_beside(_filed(body, commit_id, state="DISMISSED")) == [True, True]


@pytest.mark.parametrize("login", [CLAUDE, CODEX, GENERAL, "dieterolson"])
@pytest.mark.parametrize(
    ("body", "commit_id"),
    [
        ("Verdict: FIX-NEEDED", HEAD),
        ("Verdict: FIX-NEEDED", ""),
        ("Verdict: FIX-NEEDED", None),
        (f"Verdict: FIX-NEEDED @{HEAD}", OLD),
        (f"Commit: {HEAD}\nVerdict: FIX-NEEDED", OLD),
        (f"Verdict: FIX-NEEDED\n\nNext.\n\nVerdict: BLOCKED @{HEAD}", OLD),
        (f"STAFF_RESULT: review changes #7 @{HEAD}", OLD),
    ],
    ids=["at-head", "empty-id", "null-id", "pinned", "field-pinned", "unbound-then-pinned", "staff-pinned"],
)
def test_objection_about_the_head_still_holds(login: str, body: str, commit_id: str | None) -> None:
    assert _passes_beside(_filed(body, commit_id, login)) == [False, False]


def test_unbound_objection_in_a_comment_still_holds() -> None:
    comments = [_post("Verdict: FIX-NEEDED", CLAUDE, 7), _post(_body())]
    assert not _verdict([_commit(sha=OLD), _commit()], comments, []).pass_head_sha


# --- 5. A shared approval never undoes the dequeuer's own reapproval (finding 3) -----


def _ago(hours: float) -> str:
    return (datetime.now(UTC) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture(autouse=True)
def _full_head_in_fakes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The queue fakes use a short head, and a shared approval needs a full one."""
    for module in (guard_fakes, veto_fakes):
        monkeypatch.setattr(module, "HEAD_SHA", HEAD)


def _shared_approval(hours: float) -> Item:
    return _post(_body()) | {"created_at": _ago(hours)}


def _approval(login: str, hours: float) -> Item:
    return veto_fakes._pass_review(login, _ago(hours))


def _dequeued(*, reviews: list[Item], comments: list[Item]) -> automerge_guard.ArmResult:
    """Arm a Codex pull that Claude removed from the queue three hours ago."""
    fake = _QueueTimelineGh(
        queue_events=[(_ago(3), "removed_from_merge_queue", "manual", CLAUDE)],
        reviews=reviews,
        issue_comments=comments,
        labels=["agent-model:codex-desk-001"],
        head_date=_ago(150),
        author_login=CODEX,
        commit_messages=[f"fix: x\n\n{STRICT}"],
        commit_authors=[CODEX],
    )
    result = automerge_guard.arm_auto_merge("o/r", 1, runner=fake)
    assert fake.armed is result.armed
    return result


@pytest.mark.parametrize("shared_at", [1, 2.5], ids=["later", "earlier"])
def test_shared_approval_keeps_the_dequeuers_own_reapproval(shared_at: float) -> None:
    assert _dequeued(reviews=[_approval(CLAUDE, 2)], comments=[]).armed
    result = _dequeued(reviews=[_approval(CLAUDE, 2)], comments=[_shared_approval(shared_at)])
    assert result.armed, result.detail


@pytest.mark.parametrize(
    "approvals",
    [[], [(CLAUDE, 4)], [("d-sorggeminiagent[bot]", 2)]],
    ids=["alone", "stale-reapproval", "another-reviewer"],
)
def test_shared_approval_never_releases_a_dequeue(approvals: list[tuple[str, float]]) -> None:
    result = _dequeued(reviews=[_approval(*approval) for approval in approvals], comments=[_shared_approval(1)])
    assert result.verdict.pass_author_login == GENERAL, result.detail
    assert not result.armed
    assert "manual_dequeue_without_authorization" in result.detail
