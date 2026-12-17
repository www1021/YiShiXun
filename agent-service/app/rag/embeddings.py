"""Embedding providers. Default is local Ollama `bge-m3` (zero token cost)."""

from __future__ import annotations

import asyncio
from typing import Protocol

import httpx


class EmbeddingError(RuntimeError):
    pass


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...

    async def embed_query(self, text: str) -> list[float]: ...


class OllamaEmbedder:
    def __init__(
        self,
        base_url: str,
        model: str,
        dim: int,
        *,
        batch_size: int = 16,
        timeout_s: float = 60.0,
        max_retries: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.dim = dim
        self.batch_size = max(1, batch_size)
        self.timeout_s = timeout_s
        self.max_retries = max(0, max_retries)
        self.transport = transport

    async def _embed_batch(self, client: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        last_error: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                response = await client.post(
                    "/api/embed", json={"model": self.model, "input": batch}
                )
            except httpx.HTTPError as exc:
                last_error = exc
            else:
                if response.status_code >= 400:
                    raise EmbeddingError(
                        f"ollama embedding failed with HTTP {response.status_code}: "
                        f"{response.text[:200]}"
                    )
                try:
                    payload = response.json()
                except ValueError as exc:
                    raise EmbeddingError("ollama returned non-JSON embeddings response") from exc
                embeddings = payload.get("embeddings")
                if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                    raise EmbeddingError(
                        f"ollama returned {len(embeddings) if isinstance(embeddings, list) else 0} "
                        f"embeddings for {len(batch)} inputs"
                    )
                vectors: list[list[float]] = []
                for vector in embeddings:
                    if not isinstance(vector, list) or len(vector) != self.dim:
                        raise EmbeddingError(
                            f"expected {self.dim}-dim embeddings, got "
                            f"{len(vector) if isinstance(vector, list) else type(vector).__name__}"
                        )
                    vectors.append([float(value) for value in vector])
                return vectors
            if attempt < self.max_retries:
                await asyncio.sleep(0.5 * (attempt + 1))
        raise EmbeddingError(f"ollama embedding request failed: {last_error}")

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        vectors: list[list[float]] = []
        async with httpx.AsyncClient(
            base_url=self.base_url, timeout=self.timeout_s, transport=self.transport
        ) as client:
            for start in range(0, len(texts), self.batch_size):
                batch = texts[start : start + self.batch_size]
                vectors.extend(await self._embed_batch(client, batch))
        return vectors

    async def embed_query(self, text: str) -> list[float]:
        vectors = await self.embed([text])
        return vectors[0]
