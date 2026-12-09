"""Passage embeddings via Ollama or deterministic test vectors (#2165 slice 7).

Local-only contract (#5042): the embedder is the one place passage text is
sent to a model, so it refuses to leave the host. Two configuration paths
would silently route text off-box — a non-private ``/api/embed`` base URL and
a ``:cloud`` model tag (the local daemon proxies those to Ollama's cloud).
:func:`require_private_embedder` and :func:`require_local_embed_model` reject
both before any HTTP request is made.
"""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit

import httpx
from agent_remediation.provider_registry import LOCAL_OLLAMA_EMBEDDING_MODELS
from staff.ollama_env import ollama_base_url

log = logging.getLogger("dashboard.library.embeddings")

EMBED_DIM = int(os.environ.get("LIBRARY_EMBED_DIM", "8"))
_WORD = re.compile(r"\w+", re.UNICODE)
# Tailscale hands nodes 100.64.0.0/10 addresses; ``ipaddress`` counts them as
# shared, not private, so accept them explicitly (fleet nodes embed over these).
_SHARED_ADDRESS_SPACE = ipaddress.ip_network("100.64.0.0/10")
_TEST_LEX: dict[str, int] = {
    "golf": 0,
    "hip": 1,
    "torque": 2,
    "downswing": 3,
    "biomechanics": 4,
    "clinical": 5,
    "rehab": 6,
    "flexor": 7,
}


class PrivateEmbeddingViolation(RuntimeError):
    """The configured embedder would send passage text off the host."""


def require_private_embedder(base_url: str) -> str:
    """Return ``base_url`` without a trailing slash, or refuse a non-private host.

    Accepts loopback, RFC 1918, link-local, unique-local and Tailscale
    addresses. A hostname is refused even when it looks internal: only a
    literal IP or ``localhost`` can be proven local without a DNS lookup.
    """
    normalized = base_url.strip().rstrip("/")
    parts = urlsplit(normalized)
    if parts.scheme not in ("http", "https"):
        raise PrivateEmbeddingViolation(f"embedding endpoint must be http(s): {base_url!r}")
    host = (parts.hostname or "").lower()
    if host == "localhost":
        return normalized
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise PrivateEmbeddingViolation(
            f"embedding endpoint host {host!r} is not a literal private address; refusing to send passages off-host"
        ) from exc
    if address.is_unspecified or address.is_multicast:
        raise PrivateEmbeddingViolation(f"embedding endpoint {host!r} is not a usable unicast host")
    if address.is_loopback or address.is_private or address.is_link_local:
        return normalized
    if address.version == 4 and address in _SHARED_ADDRESS_SPACE:
        return normalized
    raise PrivateEmbeddingViolation(f"embedding endpoint {host!r} is not a private address")


def require_local_embed_model(model: str) -> str:
    """Return the model name, refusing Ollama's ``:cloud`` proxy tags."""
    name = model.strip()
    if not name or name.endswith(":cloud") or name.endswith(":cloud-fast"):
        raise PrivateEmbeddingViolation(f"embedding model {model!r} runs remotely; a local model is required")
    return name


def embed_provider() -> str:
    return os.environ.get("LIBRARY_EMBED_PROVIDER", "ollama").strip().lower()


def embed_model() -> str:
    # Default from the one provider registry (DRY, #5036): the first local
    # Ollama embedding model declared on the ollama entry.
    return os.environ.get("LIBRARY_EMBED_MODEL", LOCAL_OLLAMA_EMBEDDING_MODELS[0]).strip()


def deterministic_embedding_for_text(text: str, *, dim: int = EMBED_DIM) -> list[float]:
    vec = [0.0] * dim
    for word in _WORD.findall(text.lower()):
        idx = _TEST_LEX.get(word)
        if idx is not None and idx < dim:
            vec[idx] += 1.0
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0:
        return vec
    return [v / norm for v in vec]


def embed_texts_ollama(texts: list[str], *, model: str | None = None, base_url: str | None = None) -> list[list[float]]:
    if not texts:
        return []
    endpoint = require_private_embedder(base_url or ollama_base_url())
    model_name = require_local_embed_model(model or embed_model())
    url = f"{endpoint}/api/embed"
    payload: dict[str, Any] = {"model": model_name, "input": texts}
    try:
        resp = httpx.post(url, json=payload, timeout=120.0)
        resp.raise_for_status()
        data = resp.json()
        embeddings = data.get("embeddings")
        if not isinstance(embeddings, list):
            raise ValueError("ollama embed response missing embeddings")
        return [[float(x) for x in row] for row in embeddings]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("ollama embedding failed: %s", exc)
        raise


def passage_embedder() -> Callable[[int, str], list[float]]:
    if embed_provider() == "test":
        return lambda _pid, text: deterministic_embedding_for_text(text)
    model = embed_model()

    def _ollama(pid: int, text: str) -> list[float]:
        return embed_texts_ollama([text], model=model)[0]

    return _ollama


def query_embedding(text: str) -> list[float]:
    if embed_provider() == "test":
        return deterministic_embedding_for_text(text)
    return embed_texts_ollama([text], model=embed_model())[0]
