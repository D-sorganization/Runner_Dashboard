"""Frozen retrieval eval baseline (Alexandria PR 1, issue #5159).

The 150-query set is the merge gate for later reranker and parser slices, so
it is pinned by a canonical digest: editing it must be an explicit, reviewed
change to ``FROZEN_EVAL_SHA256``, never a silent drift.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from library import retrieval_eval as ev
from library.ingest import ingest_directory
from library.search import search_passages

from tests.library.conftest import make_text_pdf

pytestmark = pytest.mark.unit

EVAL_SET = Path(__file__).parent / "fixtures" / "retrieval_eval_v1.jsonl"


def test_frozen_set_has_150_queries_across_three_corpora() -> None:
    queries = ev.load_eval_set(EVAL_SET)

    assert len(queries) == 150
    assert {q.corpus for q in queries} == set(ev.CORPORA)
    assert all(sum(q.corpus == c for q in queries) == 50 for c in ev.CORPORA)
    assert len({q.id for q in queries}) == 150


def test_frozen_set_digest_is_pinned() -> None:
    assert ev.eval_set_digest(ev.load_eval_set(EVAL_SET)) == ev.FROZEN_EVAL_SHA256


def _write(tmp_path: Path, queries: list[dict[str, object]]) -> Path:
    path = tmp_path / "set.jsonl"
    path.write_text("".join(json.dumps(q) + chr(10) for q in queries), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "x", "corpus": "elsewhere", "query": "q", "relevant_terms": ["t"]},
        {"id": "x", "corpus": "alexandria", "query": "  ", "relevant_terms": ["t"]},
        {"id": "x", "corpus": "alexandria", "query": "q", "relevant_terms": []},
        {"id": "x", "corpus": "alexandria", "query": "q", "relevant_terms": [""]},
        {"id": "x", "corpus": "alexandria", "query": "q"},
    ],
)
def test_malformed_query_is_refused(tmp_path: Path, bad: dict[str, object]) -> None:
    with pytest.raises(ev.EvalSetError):
        ev.load_eval_set(_write(tmp_path, [bad]))


def test_empty_or_non_json_set_is_refused(tmp_path: Path) -> None:
    for body in ("", "not json"):
        path = tmp_path / "set.jsonl"
        path.write_text(body, encoding="utf-8")
        with pytest.raises(ev.EvalSetError):
            ev.load_eval_set(path)


def test_duplicate_ids_are_refused(tmp_path: Path) -> None:
    row = {"id": "x", "corpus": "alexandria", "query": "q", "relevant_terms": ["t"]}
    with pytest.raises(ev.EvalSetError):
        ev.load_eval_set(_write(tmp_path, [row, dict(row)]))


def test_metrics_on_known_rankings() -> None:
    assert ev.success_at_k([False, False, True], k=3) == 1.0
    assert ev.success_at_k([False, False, True], k=2) == 0.0
    assert ev.ndcg_at_k([True, False, False], k=10) == pytest.approx(1.0)
    assert ev.ndcg_at_k([False, True], k=10) == pytest.approx(1 / 1.584962500721156)
    assert ev.ndcg_at_k([False, False], k=10) == 0.0
    with pytest.raises(ValueError):
        ev.ndcg_at_k([True], k=0)


def test_relevance_matches_terms_case_insensitively() -> None:
    query = ev.EvalQuery(id="a", corpus="alexandria", query="q", relevant_terms=("X Factor",))
    assert ev.is_relevant(query, "The x factor stretch study")
    assert not ev.is_relevant(query, "kinematic sequence")


def test_baseline_report_over_a_real_library(tmp_path: Path) -> None:
    root = tmp_path / "lib" / "Golf"
    root.mkdir(parents=True)
    (root / "Smith - X Factor Study.pdf").write_bytes(make_text_pdf("x factor stretch at the top of the backswing"))
    (root / "Jones - Putting Primer.pdf").write_bytes(make_text_pdf("putting stroke face angle at impact"))
    db = tmp_path / "library.sqlite"
    ingest_directory(tmp_path / "lib", db_path=db)
    queries = (
        ev.EvalQuery(id="a1", corpus="alexandria", query="x factor stretch", relevant_terms=("x factor",)),
        ev.EvalQuery(id="a2", corpus="alexandria", query="putting stroke face", relevant_terms=("putting",)),
        ev.EvalQuery(id="a3", corpus="alexandria", query="hamiltonian", relevant_terms=("hamiltonian",)),
    )

    def search(text: str) -> list[str]:
        return [f"{h.title} {h.text}" for h in search_passages(db, text, k=10)]

    report = ev.run_eval(queries, search, k=10)

    assert report["alexandria"]["queries"] == 3
    assert report["alexandria"]["success_at_k"] == pytest.approx(2 / 3)
    assert report["alexandria"]["ndcg_at_10"] == pytest.approx(2 / 3)
