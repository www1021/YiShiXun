import json

import httpx
import pytest

from app.rag.embeddings import EmbeddingError, OllamaEmbedder


def _embedder(handler, **overrides) -> OllamaEmbedder:
    return OllamaEmbedder(
        base_url="http://ollama.test",
        model="bge-m3",
        dim=4,
        batch_size=overrides.pop("batch_size", 2),
        max_retries=overrides.pop("max_retries", 0),
        transport=httpx.MockTransport(handler),
        **overrides,
    )


async def test_embed_batches_requests():
    seen_inputs: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/embed"
        payload = json.loads(request.read())
        assert payload["model"] == "bge-m3"
        inputs = payload["input"]
        seen_inputs.append(inputs)
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0, 0.0, 0.0] for _ in inputs]})

    embedder = _embedder(handler, batch_size=2)
    vectors = await embedder.embed(["a", "b", "c"])
    assert len(vectors) == 3
    assert len(vectors[0]) == 4
    assert seen_inputs == [["a", "b"], ["c"]]


async def test_embed_query_returns_single_vector():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2, 0.3, 0.4]]})

    vector = await _embedder(handler).embed_query("分数的意义")
    assert vector == [0.1, 0.2, 0.3, 0.4]


async def test_embed_raises_on_http_error_and_dimension_mismatch():
    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="model not found")

    with pytest.raises(EmbeddingError, match="HTTP 500"):
        await _embedder(error_handler).embed(["a"])

    def wrong_dim(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"embeddings": [[0.1, 0.2]]})

    with pytest.raises(EmbeddingError, match="expected 4-dim"):
        await _embedder(wrong_dim).embed(["a"])


async def test_embed_retries_transport_errors():
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise httpx.ConnectError("connection reset", request=request)
        return httpx.Response(200, json={"embeddings": [[0.0, 0.0, 0.0, 1.0]]})

    embedder = _embedder(handler, max_retries=1)
    embedder.timeout_s = 1.0
    vectors = await embedder.embed(["a"])
    assert attempts["count"] == 2
    assert vectors[0][3] == 1.0
