"""Qdrant vector index wrapper (dense retrieval)."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    MatchAny,
    MatchValue,
    PointStruct,
    ScoredPoint,
    VectorParams,
)


class VectorIndex:
    def __init__(self, client: AsyncQdrantClient, collection: str, dim: int) -> None:
        self.client = client
        self.collection = collection
        self.dim = dim
        self._ensured = False
        self._lock = asyncio.Lock()

    async def ensure_collection(self) -> None:
        if self._ensured:
            return
        async with self._lock:
            if self._ensured:
                return
            exists = await self.client.collection_exists(self.collection)
            if not exists:
                await self.client.create_collection(
                    collection_name=self.collection,
                    vectors_config=VectorParams(size=self.dim, distance=Distance.COSINE),
                )
            self._ensured = True

    async def upsert(self, points: Sequence[PointStruct]) -> None:
        if not points:
            return
        await self.ensure_collection()
        await self.client.upsert(collection_name=self.collection, points=list(points), wait=True)

    async def delete_document(self, doc_id: str) -> None:
        await self.ensure_collection()
        await self.client.delete(
            collection_name=self.collection,
            points_selector=FilterSelector(
                filter=Filter(must=[FieldCondition(key="doc_id", match=MatchValue(value=doc_id))])
            ),
            wait=True,
        )

    async def search(
        self,
        vector: list[float],
        base_ids: list[str] | None,
        limit: int,
    ) -> list[ScoredPoint]:
        await self.ensure_collection()
        query_filter: Any = None
        if base_ids:
            query_filter = Filter(
                must=[FieldCondition(key="base_id", match=MatchAny(any=list(base_ids)))]
            )
        response = await self.client.query_points(
            collection_name=self.collection,
            query=vector,
            query_filter=query_filter,
            limit=limit,
            with_payload=True,
            with_vectors=True,
        )
        return list(response.points)

    async def fetch_vectors(self, ids: list[str]) -> dict[str, list[float]]:
        if not ids:
            return {}
        await self.ensure_collection()
        records = await self.client.retrieve(
            collection_name=self.collection,
            ids=ids,
            with_payload=False,
            with_vectors=True,
        )
        vectors: dict[str, list[float]] = {}
        for record in records:
            vector = record.vector
            if vector is not None and not isinstance(vector, dict):
                vectors[str(record.id)] = [float(value) for value in vector]
        return vectors

    async def count(self) -> int:
        await self.ensure_collection()
        result = await self.client.count(collection_name=self.collection, exact=True)
        return int(result.count)

    async def close(self) -> None:
        await self.client.close()
