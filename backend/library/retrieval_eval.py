"""Frozen labeled retrieval eval for library search (Alexandria PR 1, #5159).

Each query carries ``relevant_terms``: a ranked hit is relevant when its title
or text contains any term (case-insensitive). Metrics are Success@k and binary
nDCG@10 normalised within the returned ranking, aggregated per corpus. Later
reranker/parser slices gate on these numbers against the frozen set.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

CORPORA = ("alexandria", "upstreamdrift", "affinedrift")
FROZEN_EVAL_SHA256 = "438df0685d359549b10da3ac993a429dc0694d1acc7393dce122d94612cb9781"  # pragma: allowlist secret


class EvalSetError(ValueError):
    """The eval set file violates its contract."""


@dataclass(frozen=True)
class EvalQuery:
    id: str
    corpus: str
    query: str
    relevant_terms: tuple[str, ...]


def _parse_query(raw: object) -> EvalQuery:
    if not isinstance(raw, dict):
        raise EvalSetError("query entry must be an object")
    qid, corpus, text, terms = (raw.get(k) for k in ("id", "corpus", "query", "relevant_terms"))
    if not isinstance(qid, str) or not qid.strip():
        raise EvalSetError("query id must be a non-empty string")
    if corpus not in CORPORA:
        raise EvalSetError(f"query {qid}: unknown corpus")
    if not isinstance(text, str) or not text.strip():
        raise EvalSetError(f"query {qid}: query text must be non-empty")
    if not isinstance(terms, list) or not terms or not all(isinstance(t, str) and t.strip() for t in terms):
        raise EvalSetError(f"query {qid}: relevant_terms must be non-empty strings")
    return EvalQuery(id=qid, corpus=str(corpus), query=text, relevant_terms=tuple(terms))


def load_eval_set(path: Path) -> tuple[EvalQuery, ...]:
    """Load and validate a JSON Lines eval set (one query object per line); ids must be unique."""
    lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not lines:
        raise EvalSetError("eval set must contain at least one query")
    try:
        queries = tuple(_parse_query(json.loads(line)) for line in lines)
    except json.JSONDecodeError as exc:
        raise EvalSetError(f"eval set line is not valid JSON: {exc.msg}") from None
    if len({q.id for q in queries}) != len(queries):
        raise EvalSetError("query ids must be unique")
    return queries


def eval_set_digest(queries: Sequence[EvalQuery]) -> str:
    """SHA-256 of the canonical JSON form; independent of file formatting."""
    canonical = json.dumps([asdict(q) for q in queries], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_relevant(query: EvalQuery, text: str) -> bool:
    lowered = text.lower()
    return any(term.lower() in lowered for term in query.relevant_terms)


def success_at_k(flags: Sequence[bool], *, k: int) -> float:
    if k < 1:
        raise ValueError("k must be positive")
    return 1.0 if any(flags[:k]) else 0.0


def ndcg_at_k(flags: Sequence[bool], *, k: int) -> float:
    if k < 1:
        raise ValueError("k must be positive")
    top = flags[:k]
    dcg = sum(1.0 / math.log2(rank + 2) for rank, hit in enumerate(top) if hit)
    ideal = sum(1.0 / math.log2(rank + 2) for rank in range(sum(1 for hit in top if hit)))
    return dcg / ideal if ideal else 0.0


def run_eval(
    queries: Sequence[EvalQuery],
    search: Callable[[str], list[str]],
    *,
    k: int = 10,
) -> dict[str, dict[str, float]]:
    """Run ``search`` (query -> ranked hit texts) over ``queries``; report per-corpus means."""
    sums: dict[str, list[float]] = {}
    for query in queries:
        flags = [is_relevant(query, text) for text in search(query.query)]
        bucket = sums.setdefault(query.corpus, [0.0, 0.0, 0.0])
        bucket[0] += 1
        bucket[1] += success_at_k(flags, k=k)
        bucket[2] += ndcg_at_k(flags, k=min(k, 10))
    return {
        corpus: {"queries": n, "success_at_k": succ / n, "ndcg_at_10": ndcg / n}
        for corpus, (n, succ, ndcg) in sums.items()
    }
