"""长期记忆 Store：基于 LangGraph AsyncSqliteStore 的命名空间记忆。

设计要点：
- 命名空间分层：("student_type", <type>) 跨课堂沉淀学生画像表现记忆，
  ("teacher", <id>) 或自定义命名空间可供教师偏好等使用；
- 写入前做规范化、置信度阈值、精确/包含去重（命中则强化旧记忆而不是堆积重复条目）；
- 每个命名空间有容量上限，超出时按「置信度最低 → 最久未更新」淘汰；
- 召回用轻量中文关键词重叠评分（零 embedding 成本、可解释），配合时间新近度排序；
- 可查、可删、可按命名空间清空，满足隐私与可控性要求。
"""

from __future__ import annotations

import hashlib
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import aiosqlite
from langgraph.store.sqlite.aio import AsyncSqliteStore

from ..rag.db import keywords

_SPACE_RE = re.compile(r"\s+")
_NAMESPACE_LABEL_RE = re.compile(r"^[^./]+$")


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


class MemoryStore:
    def __init__(
        self,
        store: AsyncSqliteStore,
        connection: aiosqlite.Connection,
        *,
        min_confidence: float = 0.55,
        max_per_namespace: int = 200,
    ) -> None:
        self._store = store
        self._connection = connection
        self.min_confidence = min_confidence
        self.max_per_namespace = max_per_namespace

    @classmethod
    async def create(
        cls,
        db_path: Path,
        *,
        min_confidence: float = 0.55,
        max_per_namespace: int = 200,
    ) -> MemoryStore:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(str(db_path), isolation_level=None)
        store = AsyncSqliteStore(connection)
        await store.setup()
        return cls(
            store,
            connection,
            min_confidence=min_confidence,
            max_per_namespace=max_per_namespace,
        )

    async def close(self) -> None:
        await self._connection.close()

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
        return {"stored": True, "key": key, "namespace": list(ns), "value": value}

    @staticmethod
    def _score(query: str, text: str, *, updated_at: int) -> float:
        if not query.strip():
            return 0.0
        query_keywords = set(keywords(query))
        if not query_keywords:
            return 0.0
        doc_keywords = set(keywords(text))
        overlap = len(query_keywords & doc_keywords) / len(query_keywords)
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
        results: list[dict[str, Any]] = []
        for item in items:
            value = item["value"]
            text = str(value.get("text") or "")
            score = self._score(query or "", text, updated_at=int(value.get("updatedAt") or 0))
            if query and query.strip() and score <= 0.0:
                continue
            results.append({**item, "score": score})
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
        return removed

    async def stats(self) -> dict[str, Any]:
        await self._store.setup()
        items = await self._store.asearch((), limit=1000)
        namespaces: dict[str, int] = {}
        for item in items:
            label = "/".join(item.namespace)
            namespaces[label] = namespaces.get(label, 0) + 1
        return {"total": len(items), "namespaces": namespaces}
