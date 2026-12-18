"""长期记忆 Store：基于 LangGraph AsyncSqliteStore 的命名空间记忆。

设计要点：
- 命名空间按用户隔离：("user", <userId>) 保存教师偏好/个人信息/备注，
  ("student_type", <userId>, <type>) 跨课堂沉淀该用户课堂里学生画像的表现记忆
  （default 用户兼容旧的 ("student_type", <type>)）；
- 写入前做规范化、置信度阈值、精确/包含去重（命中则强化旧记忆而不是堆积重复条目）；
- 每个命名空间有容量上限，超出时按「置信度最低 → 最久未更新」淘汰；
- 召回支持 bge-m3 向量 + 中文关键词混合评分（向量存独立 memory_embeddings 表，
  按需补齐缺失向量；embedding 服务不可用时自动退回纯关键词评分，不阻塞课堂）；
- 记忆开关与用户画像按 userId 独立存储；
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

from ..identity import DEFAULT_USER_ID, namespace_owned_by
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


def _user_id_from_namespace(namespace: Sequence[str]) -> str:
    """从命名空间推导所属用户：("user", uid) 或 ("student_type", uid, type)。"""
    labels = tuple(str(label) for label in namespace)
    if labels[:1] == ("user",) and len(labels) >= 2:
        return labels[1]
    if labels[:1] == ("student_type",) and len(labels) >= 3:
        return labels[1]
    return DEFAULT_USER_ID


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
        await self._connection.execute(
            """
            CREATE TABLE IF NOT EXISTS memory_settings (
              key TEXT PRIMARY KEY,
              value TEXT NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        await self._migrate_profile_table()

    async def _migrate_profile_table(self) -> None:
        """用户画像按 userId 存储；旧版单行表（id=1）自动迁移到 default 用户。"""
        cursor = await self._connection.execute("PRAGMA table_info(memory_profile)")
        columns = [str(row[1]) for row in await cursor.fetchall()]
        await cursor.close()
        if not columns:
            await self._connection.execute(
                """
                CREATE TABLE memory_profile (
                  user_id TEXT PRIMARY KEY,
                  content TEXT NOT NULL,
                  source TEXT NOT NULL,
                  updated_at INTEGER NOT NULL
                )
                """
            )
            return
        if "user_id" in columns:
            return
        await self._connection.execute(
            """
            CREATE TABLE memory_profile_by_user (
              user_id TEXT PRIMARY KEY,
              content TEXT NOT NULL,
              source TEXT NOT NULL,
              updated_at INTEGER NOT NULL
            )
            """
        )
        await self._connection.execute(
            """
            INSERT OR REPLACE INTO memory_profile_by_user (user_id, content, source, updated_at)
            SELECT ?, content, source, updated_at FROM memory_profile WHERE id = 1
            """,
            (DEFAULT_USER_ID,),
        )
        await self._connection.execute("DROP TABLE memory_profile")
        await self._connection.execute(
            "ALTER TABLE memory_profile_by_user RENAME TO memory_profile"
        )

    @staticmethod
    def _setting_key(user_id: str) -> str:
        return f"enabled:{user_id}"

    async def is_enabled(self, user_id: str = DEFAULT_USER_ID) -> bool:
        """某个用户的长期记忆开关（默认开启）；关闭后停止召回与自动写入，已有数据保留。"""
        cursor = await self._connection.execute(
            "SELECT value FROM memory_settings WHERE key = ?", (self._setting_key(user_id),)
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None and user_id == DEFAULT_USER_ID:
            # 兼容旧版全局开关（默认用户）
            cursor = await self._connection.execute(
                "SELECT value FROM memory_settings WHERE key = 'enabled'"
            )
            row = await cursor.fetchone()
            await cursor.close()
        if row is None:
            return True
        return str(row[0]) != "0"

    async def set_enabled(self, enabled: bool, user_id: str = DEFAULT_USER_ID) -> bool:
        await self._connection.execute(
            """
            INSERT INTO memory_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (self._setting_key(user_id), "1" if enabled else "0", _now_ms()),
        )
        return bool(enabled)

    async def get_profile(self, user_id: str = DEFAULT_USER_ID) -> dict[str, Any] | None:
        cursor = await self._connection.execute(
            "SELECT content, source, updated_at FROM memory_profile WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        await cursor.close()
        if row is None:
            return None
        return {"content": str(row[0] or ""), "source": str(row[1] or "auto"), "updatedAt": int(row[2] or 0)}

    async def set_profile(
        self, content: str, *, source: str = "auto", user_id: str = DEFAULT_USER_ID
    ) -> dict[str, Any]:
        text = "\n".join(
            line for line in (normalize_text(part) for part in content.splitlines()) if line
        )[:1200]
        now = _now_ms()
        if not text:
            await self._connection.execute(
                "DELETE FROM memory_profile WHERE user_id = ?", (user_id,)
            )
            return {"content": "", "source": "empty", "updatedAt": now}
        await self._connection.execute(
            """
            INSERT INTO memory_profile (user_id, content, source, updated_at) VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
              content = excluded.content,
              source = excluded.source,
              updated_at = excluded.updated_at
            """,
            (user_id, text, source, now),
        )
        return {"content": text, "source": source, "updatedAt": now}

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
        if not await self.is_enabled(_user_id_from_namespace(ns)):
            return {"stored": False, "reason": "disabled", "namespace": list(ns)}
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

    async def update(
        self,
        namespace: Sequence[str],
        key: str,
        *,
        text: str | None = None,
        kind: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """编辑一条记忆（内容 / 类型 / 元数据），内容变化时同步重算向量。"""
        ns = _validate_namespace(namespace)
        if not key:
            raise MemoryStoreError("key 不能为空。")
        await self._store.setup()
        existing = await self._store.aget(ns, key)
        if existing is None:
            return None
        value = dict(existing.value)
        text_changed = False
        if text is not None:
            norm = normalize_text(text)
            if len(norm) < 4:
                raise MemoryStoreError("记忆内容过短（至少 4 个字符）。")
            norm = norm[:240]
            if norm != value.get("text"):
                value["text"] = norm
                text_changed = True
        if kind is not None and str(kind).strip():
            value["kind"] = str(kind).strip()[:24]
        if metadata is not None:
            value["metadata"] = {**(value.get("metadata") or {}), **metadata}
        value["updatedAt"] = _now_ms()
        value["edited"] = True
        await self._store.aput(ns, key, value)
        if text_changed:
            await self._embed_and_store(ns, key, str(value.get("text") or ""))
        return {
            "key": key,
            "namespace": list(ns),
            "value": value,
            "createdAt": existing.created_at,
            "updatedAt": existing.updated_at,
        }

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
        kinds: Sequence[str] | None = None,
        track: bool = False,
    ) -> list[dict[str, Any]]:
        ns = _validate_namespace(namespace)
        await self._store.setup()
        query_text = (query or "").strip()
        # 关闭记忆后停止召回（仍允许 query=None 的管理列表查看已有数据）。
        if query_text and not await self.is_enabled(_user_id_from_namespace(ns)):
            return []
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
        if kinds:
            allowed = {str(kind) for kind in kinds}
            items = [item for item in items if str(item["value"].get("kind") or "note") in allowed]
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
        selected = results[: max(1, limit)]
        if track and query_text and selected:
            await self._touch_usage(selected)
        return selected

    async def _touch_usage(self, entries: list[dict[str, Any]]) -> None:
        """记录记忆被引用次数（用于记忆管理页展示「被引用 N 次」）。"""
        now = _now_ms()
        for entry in entries:
            try:
                ns = _validate_namespace(entry["namespace"])
                item = await self._store.aget(ns, str(entry["key"]))
                if item is None:
                    continue
                value = dict(item.value)
                metadata = dict(value.get("metadata") or {})
                metadata["useCount"] = int(metadata.get("useCount") or 0) + 1
                metadata["lastUsedAt"] = now
                value["metadata"] = metadata
                await self._store.aput(ns, str(entry["key"]), value)
                entry["value"] = value
            except Exception as exc:  # noqa: BLE001 - usage tracking is best effort
                logger.debug("更新记忆引用次数失败：%s", exc)

    async def list_memories(
        self, namespace: Sequence[str], *, limit: int = 50, exact: bool = True
    ) -> list[dict[str, Any]]:
        return await self.search(namespace, query=None, limit=limit, exact=exact)

    async def list_all(
        self, *, limit: int = 200, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """跨命名空间列出记忆，供前端记忆管理页查看与删除；传 user_id 时只返回该用户的。"""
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
            if user_id is None or namespace_owned_by(item.namespace, user_id)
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

    async def stats(self, *, user_id: str | None = None) -> dict[str, Any]:
        await self._store.setup()
        raw = await self._store.asearch((), limit=1000)
        items = [
            item
            for item in raw
            if user_id is None or namespace_owned_by(item.namespace, user_id)
        ]
        namespaces: dict[str, int] = {}
        kinds: dict[str, int] = {}
        for item in items:
            label = "/".join(item.namespace)
            namespaces[label] = namespaces.get(label, 0) + 1
            kind = str((item.value or {}).get("kind") or "note")
            kinds[kind] = kinds.get(kind, 0) + 1
        embedded = 0
        if self._embedder is not None:
            cursor = await self._connection.execute(
                "SELECT namespace FROM memory_embeddings WHERE model = ?", (self._vector_model(),)
            )
            rows = await cursor.fetchall()
            await cursor.close()
            embedded = sum(
                1
                for (label,) in rows
                if user_id is None or namespace_owned_by(str(label).split("/"), user_id)
            )
        owner = user_id or DEFAULT_USER_ID
        profile = await self.get_profile(owner)
        return {
            "total": len(items),
            "namespaces": namespaces,
            "kinds": kinds,
            "enabled": await self.is_enabled(owner),
            "profile": {
                "exists": bool(profile and profile.get("content")),
                "source": profile.get("source") if profile else None,
                "updatedAt": profile.get("updatedAt") if profile else None,
            },
            "vector": {
                "enabled": self._embedder is not None,
                "model": self._vector_model() or None,
                "embedded": embedded,
            },
        }
