from __future__ import annotations

import hashlib
import math
import re

from qdrant_client import AsyncQdrantClient

from app.config import Settings
from app.rag.db import RagDatabase
from app.rag.service import RagService
from app.rag.vector import VectorIndex


class FakeEmbedder:
    """Deterministic char-trigram hashing embedder; no network involved."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim
        self.fail = False
        self.calls = 0

    def vector_for(self, text: str) -> list[float]:
        values = [0.0] * self.dim
        compact = re.sub(r"\s+", "", text)
        if not compact:
            return values
        grams = [compact[i : i + 3] for i in range(max(1, len(compact) - 2))]
        for gram in grams:
            digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=4).digest()
            values[int.from_bytes(digest, "big") % self.dim] += 1.0
        norm = math.sqrt(sum(value * value for value in values))
        return [value / norm for value in values] if norm else values

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        if self.fail:
            raise RuntimeError("embedding service down")
        return [self.vector_for(text) for text in texts]

    async def embed_query(self, text: str) -> list[float]:
        if self.fail:
            raise RuntimeError("embedding service down")
        return self.vector_for(text)


def make_settings(tmp_path, **overrides) -> Settings:
    values = {
        "agent_data_dir": tmp_path,
        "qdrant_collection": "test_chunks",
        "agent_embedding_dim": 256,
        "rag_min_vector_score": 0.25,
        "rag_min_query_overlap": 2,
    }
    values.update(overrides)
    return Settings(**values)


async def make_service(
    tmp_path,
    *,
    embedder: FakeEmbedder | None = None,
    **setting_overrides,
) -> RagService:
    settings = make_settings(tmp_path, **setting_overrides)
    db = RagDatabase(settings.rag_db_path)
    qdrant = AsyncQdrantClient(path=str(tmp_path / "qdrant"))
    vector_index = VectorIndex(qdrant, settings.qdrant_collection, settings.agent_embedding_dim)
    return RagService(
        settings, embedder or FakeEmbedder(settings.agent_embedding_dim), vector_index, db
    )
