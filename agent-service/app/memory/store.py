"""长期记忆 Store：基于 LangGraph AsyncSqliteStore 的命名空间记忆。

设计要点：
- 命名空间分层：("student_type", <type>) 跨课堂沉淀学生画像表现记忆，
  ("teacher", <id>) 或自定义命名空间可供教师偏好等使用；
- 写入前做规范化、置信度阈值、精确/包含去重（命中则强化旧记忆而不是堆积重复条目）；
- 每个命名空间有容量上限，超出时按「置信度最低 → 最久未更新」淘汰；
- 召回支持 bge-m3 向量 + 中文关键词混合评分（向量存独立 memory_embeddings 表，
  按需补齐缺失向量；embedding 服务不可用时自动退回纯关键词评分，不阻塞课堂）；
- 可查、可删、可按命名空间清空，满足隐私与可控性要求。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
import struct
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import aiosqlite
from langgraph.store.sqlite.aio import AsyncSqliteStore

from ..rag.db import keywords
from ..rag.embeddings import Embedder

logger = logging.getLogger(__name__)

_SPACE_RE = re.compile(r"\s+")
_NAMESPACE_LABEL_RE = re.compile(r"^[^./]+$")
_MAX_BACKFILL_PER_SEARCH = 32


class MemoryStoreError(RuntimeError):
    pass


def normalize_text(text: str) -> str:
    return _SPACE_RE.sub(" ", text).strip()


def _validate_namespace(namespace: Sequence[str]) -> tuple[str, ...]:
    labels = tuple(str(label).strip() for label in namespace)
    if not labels or any(not label or not _NAMESPACE_LABEL_RE.match(label) for label in labels):
        raise MemoryStoreError("namespace 不能为空，且每段不能包含 '.'、'/' 或空白。")
    return labels


def _memory_key(namespace: tuple[str, ...], norm_text: str) -> str:
    digest = hashlib.sha1(f"{'/'.join(namespace)}|{norm_text}".encode()).hexdigest()[:16]
    return f"mem_{digest}"


def _now_ms() -> int:
    return int(time.time() * 1000)


def _namespace_label(namespace: Sequence[str]) -> str:
    return "/".join(str(label) for label in namespace)


def _normalize_vector(vector: Sequence[float]) -> list[float] | None:
    values = [float(value) for value in vector]
    if not values:
        return None
    norm = math.sqrt(math.fsum(value * value for value in values))
    if norm <= 0.0 or not math.isfinite(norm):
        return None
    return [value / norm for value in values]


class MemoryStore:
    def __init__(
        self,
        store: AsyncSqliteStore,
        connection: aiosqlite.Connection,
        *,
        min_confidence: float = 0.55,
        max_per_namespace: int = 200,
        embedder: Embedder | None = None,
        vector_weight: float = 0.65,
        min_vector_score: float = 0.55,
    ) -> None:
        self._store = store
        self._connection = connection
        self.min_confidence = min_confidence
        self.max_per_namespace = max_per_namespace
        self._embedder = embedder
        self.vector_weight = max(0.0, min(0.9, float(vector_weight)))
        self.min_vector_score = max(0.0, min(1.0, float(min_vector_score)))

    @classmethod
    async def create(
        cls,
        db_path: Path,
        *,
        min_confidence: float = 0.55,
        max_per_namespace: int = 200,
        embedder: Embedder | None = None,
        vector_weight: float = 0.65,
        min_vector_score: float = 0.55,
    ) -> MemoryStore:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(str(db_path), isolation_level=None)
        store = AsyncSqliteStore(connection)
        await store.setup()
        instance = cls(
            store,
            connection,
            min_confidence=min_confidence,
            max_per_namespace=max_per_namespace,
            embedder=embedder,
            vector_weight=vector_weight,
            min_vector_score=min_vector_score,
        )
        await instance._ensure_vector_table()
        return instance

    async def close(self) -> None:
        await self._connection.close()

    async def _ensure_vector_table(self) -> None:
        await self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_embeddings (
              key TEXT PRIMARY KEY,
              namespace TEXT NOT NULL,
              model TEXT NOT NULL,
              dim INTEGER NOT NULL,
              vector BLOB NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        await self._connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_model ON memory_embeddings(model)"
        )

    @property
    def vector_enabled(self) -> bool:
        return self._embedder is not None

    def _vector_model(self) -> str:
        if self._embedder is None:
            return ""
        return str(getattr(self._embedder, "model", "") or "default")

    async def _store_vector(
        self, namespace: Sequence[str], key: str, model: str, vector: Sequence[float]
    ) -> bool:
        normalized = _normalize_vector(vector)
        if normalized is None:
            return False
        await self._connection.execute(
            """
            INSERT INTO memory_embeddings (key, namespace, model, dim, vector, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET
              namespace = excluded.namespace,
              model = excluded.model,
              dim = excluded.dim,
              vector = excluded.vector,
              updated_at = excluded.updated_at
            """,
            (
                key,
                _namespace_label(namespace),
                model,
                len(normalized),
                struct.pack(f"<{len(normalized)}f", *normalized),
                _now_ms(),
            ),
        )
        return True

    async def _embed_and_store(self, namespace: Sequence[str], key: str, text: str) -> None:
        if self._embedder is None:
            return
        try:
            vectors = await self._embedder.embed([text])
        except Exception as exc:  # noqa: BLE001 - embedding is best effort
            logger.warning("记忆向量化失败（%s）：%s", key, exc)
            return
        if vectors:
            await self._store_vector(namespace, key, self._vector_model(), vectors[0])

    async def _delete_vectors(self, keys: Sequence[str]) -> None:
        for key in keys:
            await self._connection.execute("DELETE FROM memory_embeddings WHERE key = ?", (key,))

    async def _load_vectors(self, model: str, keys: set[str]) -> dict[str, tuple[float, ...]]:
        cursor = await self._connection.execute(
            "SELECT key, dim, vector FROM memory_embeddings WHERE model = ?", (model,)
        )
        rows = await cursor.fetchall()
        await cursor.close()
        vectors: dict[str, tuple[float, ...]] = {}
        for key, dim, blob in rows:
            if key not in keys:
                continue
            try:
                values = struct.unpack(f"<{int(dim)}f", blob)
            except struct.error:
                continue
            vectors[str(key)] = tuple(float(value) for value in values)
        return vectors

    async def _prepare_vectors(
        self, items: list[dict[str, Any]], query_text: str
    ) -> tuple[tuple[float, ...] | None, dict[str, tuple[float, ...]]]:
        """一次性向量化查询与缺失向量的记忆（按需补齐，单次最多 32 条），失败返回空。"""
        if self._embedder is None:
            return None, {}
        model = self._vector_model()
        stored = await self._load_vectors(model, {str(item["key"]) for item in items})
        missing = [item for item in items if str(item["key"]) not in stored]
        texts = [query_text]
        backfill = missing[:_MAX_BACKFILL_PER_SEARCH]
        texts.extend(str(item["value"].get("text") or "") for item in backfill)
        try:
            vectors = await self._embedder.embed(texts)
        except Exception as exc:  # noqa: BLE001 - fall back to keyword scoring
            logger.warning("记忆向量召回不可用，回退关键词评分：%s", exc)
            return None, {}
        if not isinstance(vectors, list) or len(vectors) != len(texts):
            return None, {}
        query_vector = _normalize_vector(vectors[0])
        if query_vector is None:
            return None, {}
        available = dict(stored)
        for item, vector in zip(backfill, vectors[1:], strict=True):
            normalized = _normalize_vector(vector)
            if normalized is None:
                continue
            if await self._store_vector(
                tuple(item["namespace"]), str(item["key"]), model, normalized
            ):
                available[str(item["key"])] = tuple(normalized)
        return tuple(query_vector), available

    async def _exact_items(self, namespace: tuple[str, ...], limit: int = 500) -> list[dict[str, Any]]:
        items = await self._store.asearch(namespace, limit=limit)
        result: list[dict[str, Any]] = []
        for item in items:
            if tuple(item.namespace) != namespace:
                continue
            result.append(
                {
                    "key": item.key,
                    "namespace": list(item.namespace),
                    "value": dict(item.value),
                    "createdAt": item.created_at,
                    "updatedAt": item.updated_at,
                }
            )
        return result

    async def remember(
        self,
        namespace: Sequence[str],
        *,
        text: str,
        kind: str = "note",
        confidence: float = 0.7,
        source: str = "agent",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ns = _validate_namespace(namespace)
        norm = normalize_text(text)
        if len(norm) < 4:
            raise MemoryStoreError("记忆内容过短（至少 4 个字符）。")
        if len(norm) > 240:
            norm = norm[:240]
        confidence = max(0.0, min(1.0, float(confidence)))
        if confidence < self.min_confidence:
            return {"stored": False, "reason": "low_confidence", "namespace": list(ns)}
        await self._store.setup()

        existing = await self._exact_items(ns, limit=self.max_per_namespace + 50)
        now = _now_ms()
        for item in existing:
            other = str(item["value"].get("text") or "")
            if other == norm or (len(norm) >= 6 and norm in other) or (
                len(other) >= 6 and other in norm
            ):
                value = {
                    **item["value"],
                    "confidence": max(float(item["value"].get("confidence") or 0), confidence),
                    "reinforceCount": int(item["value"].get("reinforceCount") or 1) + 1,
                    "updatedAt": now,
                }
                await self._store.aput(ns, item["key"], value)
                return {
                    "stored": False,
                    "reason": "duplicate",
                    "key": item["key"],
                    "namespace": list(ns),
                    "reinforceCount": value["reinforceCount"],
                }

        if len(existing) >= self.max_per_namespace:
            ranked = sorted(
                existing,
                key=lambda item: (
                    float(item["value"].get("confidence") or 0),
                    int(item["value"].get("updatedAt") or 0),
                ),
            )
            for victim in ranked[: len(existing) - self.max_per_namespace + 1]:
                await self._store.adelete(ns, victim["key"])
                await self._delete_vectors([victim["key"]])

        key = _memory_key(ns, norm)
        value = {
            "text": norm,
            "kind": kind,
            "confidence": confidence,
            "source": source,
            "metadata": metadata or {},
            "createdAt": now,
            "updatedAt": now,
            "reinforceCount": 1,
        }
        await self._store.aput(ns, key, value)
        await self._embed_and_store(ns, key, norm)
        return {"stored": True, "key": key, "namespace": list(ns), "value": value}

    @staticmethod
    def _keyword_overlap(query_keywords: set[str], text: str) -> float:
        if not query_keywords:
            return 0.0
        doc_keywords = set(keywords(text))
        if not doc_keywords:
            return 0.0
        return len(query_keywords & doc_keywords) / len(query_keywords)

    @staticmethod
    def _score(query: str, text: str, *, updated_at: int) -> float:
        """纯关键词评分（无 embedding 或向量化失败时使用）。"""
        query_keywords = set(keywords(query))
        overlap = MemoryStore._keyword_overlap(query_keywords, text)
        if overlap <= 0:
            return 0.0
        recency = min(1.0, max(0.0, updated_at / 1.0e13))
        return round(0.95 * overlap + 0.05 * recency, 4)

    async def search(
        self,
        namespace: Sequence[str],
        *,
        query: str | None = None,
        limit: int = 5,
        exact: bool = True,
    ) -> list[dict[str, Any]]:
        ns = _validate_namespace(namespace)
        await self._store.setup()
        items = await self._exact_items(ns, limit=500)
        if not exact:
            # 前缀命名空间：重新按前缀取（例如 ("student_type",)）
            raw = await self._store.asearch(ns, limit=500)
            items = [
                {
                    "key": item.key,
                    "namespace": list(item.namespace),
                    "value": dict(item.value),
                    "createdAt": item.created_at,
                    "updatedAt": item.updated_at,
                }
                for item in raw
                if tuple(item.namespace)[: len(ns)] == ns
            ]
        query_text = (query or "").strip()
        query_keywords = set(keywords(query_text)) if query_text else set()
        query_vector: tuple[float, ...] | None = None
        vectors: dict[str, tuple[float, ...]] = {}
        if query_text and self._embedder is not None and items:
            query_vector, vectors = await self._prepare_vectors(items, query_text)
        results: list[dict[str, Any]] = []
        for item in items:
            value = item["value"]
            text = str(value.get("text") or "")
            if not query_text:
                results.append({**item, "score": 0.0})
                continue
            updated_at = int(value.get("updatedAt") or 0)
            overlap = self._keyword_overlap(query_keywords, text)
            recency = min(1.0, max(0.0, updated_at / 1.0e13))
            vector = vectors.get(str(item["key"]))
            if query_vector is not None and vector is not None:
                vector_score = max(
                    0.0, math.fsum(a * b for a, b in zip(query_vector, vector, strict=False))
                )
                if vector_score < self.min_vector_score and overlap <= 0:
                    continue
                score = round(
                    self.vector_weight * vector_score
                    + (0.95 - self.vector_weight) * overlap
                    + 0.05 * recency,
                    4,
                )
                results.append(
                    {**item, "score": score, "match": "vector", "vectorScore": round(vector_score, 4)}
                )
                continue
            if overlap <= 0:
                continue
            results.append(
                {**item, "score": round(0.95 * overlap + 0.05 * recency, 4), "match": "keyword"}
            )
        results.sort(
            key=lambda entry: (
                -entry["score"],
                -int(entry["value"].get("updatedAt") or 0),
                -int(entry["value"].get("createdAt") or 0),
            )
        )
        return results[: max(1, limit)]

    async def list_memories(
        self, namespace: Sequence[str], *, limit: int = 50, exact: bool = True
    ) -> list[dict[str, Any]]:
        return await self.search(namespace, query=None, limit=limit, exact=exact)

    async def list_all(self, *, limit: int = 200) -> list[dict[str, Any]]:
        """跨命名空间列出全部记忆，供前端记忆管理页查看与删除。"""
        await self._store.setup()
        raw = await self._store.asearch((), limit=max(1, min(1000, int(limit))))
        items = [
            {
                "key": item.key,
                "namespace": list(item.namespace),
                "value": dict(item.value),
                "createdAt": item.created_at,
                "updatedAt": item.updated_at,
            }
            for item in raw
        ]
        items.sort(
            key=lambda entry: -int(entry["value"].get("updatedAt") or entry.get("updatedAt") or 0)
        )
        return items[: max(1, int(limit))]

    async def delete(self, namespace: Sequence[str], key: str) -> bool:
        ns = _validate_namespace(namespace)
        if not key:
            raise MemoryStoreError("key 不能为空。")
        await self._store.setup()
        existing = await self._store.aget(ns, key)
        if existing is None:
            return False
        await self._store.adelete(ns, key)
        await self._delete_vectors([key])
        return True

    async def clear_namespace(self, namespace: Sequence[str], *, exact: bool = True) -> int:
        ns = _validate_namespace(namespace)
        await self._store.setup()
        items = await self._exact_items(ns, limit=500)
        if not exact:
            raw = await self._store.asearch(ns, limit=500)
            items = [
                {"key": item.key, "namespace": list(item.namespace)}
                for item in raw
                if tuple(item.namespace)[: len(ns)] == ns
            ]
        removed = 0
        for item in items:
            await self._store.adelete(tuple(item["namespace"]), item["key"])
            removed += 1
        label = _namespace_label(ns)
        if exact:
            await self._connection.execute(
                "DELETE FROM memory_embeddings WHERE namespace = ?", (label,)
            )
        else:
            await self._connection.execute(
                "DELETE FROM memory_embeddings WHERE namespace = ? OR namespace LIKE ?",
                (label, f"{label}/%"),
            )
        return removed

    async def stats(self) -> dict[str, Any]:
        await self._store.setup()
        items = await self._store.asearch((), limit=1000)
        namespaces: dict[str, int] = {}
        for item in items:
            label = "/".join(item.namespace)
            namespaces[label] = namespaces.get(label, 0) + 1
        embedded = 0
        if self._embedder is not None:
            cursor = await self._connection.execute(
                "SELECT COUNT(*) FROM memory_embeddings WHERE model = ?", (self._vector_model(),)
            )
            row = await cursor.fetchone()
            await cursor.close()
            embedded = int(row[0] or 0) if row else 0
        return {
            "total": len(items),
            "namespaces": namespaces,
            "vector": {
                "enabled": self._embedder is not None,
                "model": self._vector_model() or None,
                "embedded": embedded,
            },
        }
