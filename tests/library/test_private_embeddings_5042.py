"""Local-only Ollama embedder fence (issue #5042, WP6 of epic #5044).

The library embedder must never send passage text off the host. Ollama's
``/api/embed`` runs locally, but two configuration paths silently route the
text to a remote server: a non-private base URL, and a ``:cloud`` model tag
(the local daemon proxies those requests to Ollama's cloud). Both are refused
before any HTTP request is made.
"""

from __future__ import annotations

from typing import Any

import pytest
from library import embeddings

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:11434",
        "http://localhost:11434/",
        "http://[::1]:11434",
        "http://172.20.16.1:11434",
        "http://10.0.0.1:11434",
        "http://192.168.1.20:11434",
        "http://100.64.254.11:11434",
        "http://169.254.10.2:11434",
    ],
)
def test_private_endpoints_are_accepted(url: str) -> None:
    assert embeddings.require_private_embedder(url) == url.rstrip("/")


@pytest.mark.parametrize(
    "url",
    [
        "https://embed.example.com",
        "http://8.8.8.8:11434",
        "http://0.0.0.0:11434",
        "http://[2001:4860:4860::8888]:11434",
        "http://ollama.internal:11434",
        "ftp://127.0.0.1:11434",
        "not-a-url",
    ],
)
def test_non_private_endpoints_are_refused(url: str) -> None:
    with pytest.raises(embeddings.PrivateEmbeddingViolation):
        embeddings.require_private_embedder(url)


def test_cloud_model_is_refused() -> None:
    assert embeddings.require_local_embed_model("nomic-embed-text") == "nomic-embed-text"
    with pytest.raises(embeddings.PrivateEmbeddingViolation):
        embeddings.require_local_embed_model("nomic-embed-text:cloud")


def test_public_endpoint_is_refused_before_any_http(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(embeddings.httpx, "post", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(embeddings.PrivateEmbeddingViolation):
        embeddings.embed_texts_ollama(["passage"], base_url="https://embed.example.com")

    assert calls == []


def test_cloud_model_is_refused_before_any_http(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(embeddings.httpx, "post", lambda *a, **k: calls.append((a, k)))

    with pytest.raises(embeddings.PrivateEmbeddingViolation):
        embeddings.embed_texts_ollama(["passage"], base_url="http://127.0.0.1:11434", model="nomic-embed-text:cloud")

    assert calls == []


def test_private_endpoint_still_embeds(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"embeddings": [[1.0, 0.0]]}

    seen: list[str] = []

    def _post(url: str, json: dict[str, Any], timeout: float) -> _Response:
        seen.append(url)
        return _Response()

    monkeypatch.setattr(embeddings.httpx, "post", _post)

    vectors = embeddings.embed_texts_ollama(["passage"], base_url="http://127.0.0.1:11434")

    assert vectors == [[1.0, 0.0]]
    assert seen == ["http://127.0.0.1:11434/api/embed"]
