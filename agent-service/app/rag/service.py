"""RAG ingestion + hybrid retrieval (BM25 + dense + RRF + MMR + refusal)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct

from ..config import Settings
from ..observability import observe_span
from .chunk import Chunk, chunk_document
from .clean import clean_document
from .db import RagDatabase, keywords
from .embeddings import Embedder, OllamaEmbedder
from .models import RagIngestFromNodeRequest, RagIngestRequest, RagSearchRequest
from .vector import VectorIndex

SNIPPET_CHARS = 240
OVERLAP_SEARCH_LIMIT = 200


class RagError(RuntimeError):
    status_code = 500


class RagValidationError(RagError):
    status_code = 400


class RagNotFoundError(RagError):
    status_code = 404


class RagUnavailableError(RagError):
    status_code = 503


@dataclass
class _Candidate:
    chunk_id: str
    rrf: float = 0.0
    rrf_norm: float = 0.0
    bm25_rank: int | None = None
    dense_rank: int | None = None
    dense_score: float | None = None
    vector: list[float] | None = None
    overlap: int = 0
    row: dict[str, Any] = field(default_factory=dict)


def _cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right, strict=False))
    norm_left = math.sqrt(sum(a * a for a in left))
    norm_right = math.sqrt(sum(b * b for b in right))
    if norm_left == 0 or norm_right == 0:
        return 0.0
    return dot / (norm_left * norm_right)


def merge_overlapping_chunks(chunks: list[str]) -> str:
    """Merge the fixed-window overlapping chunks stored by the Node service."""
    merged = ""
    for raw in chunks:
        piece = (raw or "").strip()
        if not piece:
            continue
        if not merged:
            merged = piece
            continue
        max_overlap = min(len(merged), len(piece), OVERLAP_SEARCH_LIMIT)
        overlap = 0
        for size in range(max_overlap, 1, -1):
            if merged.endswith(piece[:size]):
                overlap = size
                break
        if overlap:
            merged += piece[overlap:]
        elif merged.endswith(("\n", " ")):
            merged += piece
        else:
            merged += " " + piece
    return merged


def _read_node_document(db_path: Path, document_id: str) -> dict[str, Any] | None:
    db_path = Path(db_path)
    if not db_path.exists():
        return None
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            """
            SELECT d.id, d.name, d.base_id, d.type, d.resource_type, d.subject,
                   d.school_stage, d.tags, b.name AS base_name
            FROM knowledge_documents d
            JOIN knowledge_bases b ON b.id = d.base_id
            WHERE d.id = ?
            """,
            (document_id,),
        ).fetchone()
        if row is None:
            return None
        chunks = conn.execute(
            "SELECT content FROM knowledge_chunks WHERE document_id = ? ORDER BY chunk_index",
            (document_id,),
        ).fetchall()
        try:
            tags = json.loads(row["tags"] or "[]")
        except ValueError:
            tags = []
        return {
            "documentId": str(row["id"]),
            "documentName": str(row["name"]),
            "baseId": str(row["base_id"]),
            "baseName": str(row["base_name"]),
            "text": merge_overlapping_chunks([str(item["content"]) for item in chunks]),
            "metadata": {
                "resourceType": row["resource_type"],
                "subject": row["subject"],
                "schoolStage": row["school_stage"],
                "tags": tags,
                "sourceFileType": row["type"],
            },
        }
    finally:
        conn.close()


def _list_node_documents(db_path: Path) -> list[dict[str, str]]:
    db_path = Path(db_path)
    if not db_path.exists():
        return []
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        rows = conn.execute(
            "SELECT id, name, base_id FROM knowledge_documents ORDER BY created_at"
        ).fetchall()
    finally:
        conn.close()
    return [
        {"documentId": str(row[0]), "documentName": str(row[1]), "baseId": str(row[2])}
        for row in rows
    ]


class RagService:
    def __init__(
        self,
        settings: Settings,
        embedder: Embedder,
        vector_index: VectorIndex,
        db: RagDatabase,
    ) -> None:
        self.settings = settings
        self.embedder = embedder
        self.vector_index = vector_index
        self.db = db
        self._closed = False

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.db.close()
        try:
            await self.vector_index.close()
        except Exception:
            pass

    async def ingest(self, request: RagIngestRequest) -> dict[str, Any]:
        return await self._ingest_text(
            document_id=request.documentId,
            document_name=request.documentName or request.documentId,
            base_id=request.baseId,
            base_name=request.baseName,
            text=request.text,
            metadata=request.metadata,
            force=request.force,
        )

    async def ingest_from_node(self, request: RagIngestFromNodeRequest) -> dict[str, Any]:
        document = await asyncio.to_thread(
            _read_node_document, self.settings.node_knowledge_db_path, request.documentId
        )
        if document is None:
            raise RagNotFoundError(f"document {request.documentId} not found in node knowledge db")
        return await self._ingest_text(
            document_id=document["documentId"],
            document_name=document["documentName"],
            base_id=document["baseId"],
            base_name=document["baseName"],
            text=document["text"],
            metadata=document["metadata"],
            force=request.force,
        )

    async def reindex_from_node(self) -> dict[str, Any]:
        documents = await asyncio.to_thread(
            _list_node_documents, self.settings.node_knowledge_db_path
        )
        results: list[dict[str, Any]] = []
        for document in documents:
            try:
                result = await self.ingest_from_node(
                    RagIngestFromNodeRequest(documentId=document["documentId"])
                )
                results.append(
                    {
                        "documentId": document["documentId"],
                        "ok": True,
                        "skipped": result["skipped"],
                        "children": result["children"],
                    }
                )
            except Exception as exc:  # noqa: BLE001 - report per-document failures
                results.append(
                    {"documentId": document["documentId"], "ok": False, "error": str(exc)}
                )
        return {
            "total": len(results),
            "ok": sum(1 for item in results if item["ok"]),
            "results": results,
        }

    async def delete_document(self, document_id: str) -> dict[str, Any]:
        existed = self.db.delete_document(document_id)
        warning: str | None = None
        try:
            await self.vector_index.delete_document(document_id)
        except Exception as exc:  # noqa: BLE001 - DB delete already succeeded
            warning = f"vector delete failed: {exc}"
        return {"documentId": document_id, "deleted": existed, "warning": warning}

    async def stats(self) -> dict[str, Any]:
        counts = self.db.stats()
        vector_points: int | None
        warning: str | None = None
        try:
            vector_points = await self.vector_index.count()
        except Exception as exc:  # noqa: BLE001 - qdrant may be offline
            vector_points = None
            warning = f"qdrant unavailable: {exc}"
        return {
            **counts,
            "vectorPoints": vector_points,
            "collection": self.vector_index.collection,
            "embeddingModel": self.settings.agent_embedding_model,
            "warning": warning,
        }

    async def _ingest_text(
        self,
        *,
        document_id: str,
        document_name: str,
        base_id: str,
        base_name: str,
        text: str,
        metadata: dict[str, Any],
        force: bool,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        raw_text = (text or "").strip()
        if not document_id or not base_id:
            raise RagValidationError("baseId and documentId are required")
        if not raw_text:
            raise RagValidationError("text is empty")

        cleaned = clean_document(raw_text)
        if len(cleaned.text) < 20:
            raise RagValidationError("document has no meaningful text after cleaning")

        content_hash = hashlib.sha256(cleaned.text.encode("utf-8")).hexdigest()
        existing = self.db.get_document(document_id)
        if existing and existing["content_hash"] == content_hash and not force:
            return {
                "documentId": document_id,
                "skipped": True,
                "parents": int(existing["parent_count"]),
                "children": int(existing["chunk_count"]),
                "charsBefore": cleaned.stats.original_chars,
                "charsAfter": cleaned.stats.cleaned_chars,
                "clean": asdict(cleaned.stats),
                "durationMs": round((time.perf_counter() - started) * 1000, 1),
            }

        plan = chunk_document(
            document_id,
            cleaned.text,
            parent_size=self.settings.rag_parent_size,
            child_size=self.settings.rag_child_size,
            overlap_ratio=self.settings.rag_child_overlap_ratio,
        )
        if not plan.children:
            raise RagValidationError("no chunks produced from document")

        try:
            vectors = await self.embedder.embed(
                [f"{child.heading_path} {child.content}".strip() for child in plan.children]
            )
        except Exception as exc:
            raise RagUnavailableError(f"embedding unavailable: {exc}") from exc
        if len(vectors) != len(plan.children):
            raise RagUnavailableError(
                f"embedding count mismatch: expected {len(plan.children)}, got {len(vectors)}"
            )

        points = [
            PointStruct(
                id=child.id,
                vector=vectors[index],
                payload={
                    "doc_id": document_id,
                    "base_id": base_id,
                    "base_name": base_name,
                    "doc_name": document_name,
                    "parent_id": child.parent_id,
                    "chunk_index": child.chunk_index,
                    "heading_path": child.heading_path,
                    "page": child.page,
                },
            )
            for index, child in enumerate(plan.children)
        ]

        try:
            await self.vector_index.delete_document(document_id)
            await self.vector_index.upsert(points)
        except Exception as exc:
            raise RagUnavailableError(f"vector index unavailable: {exc}") from exc

        self.db.replace_document(
            document={
                "doc_id": document_id,
                "base_id": base_id,
                "base_name": base_name,
                "doc_name": document_name,
                "content_hash": content_hash,
                "metadata": json.dumps(metadata or {}, ensure_ascii=False),
                "ingested_at": datetime.now(UTC).isoformat(),
            },
            parents=plan.parents,
            children=plan.children,
        )

        return {
            "documentId": document_id,
            "skipped": False,
            "parents": len(plan.parents),
            "children": len(plan.children),
            "charsBefore": cleaned.stats.original_chars,
            "charsAfter": cleaned.stats.cleaned_chars,
            "clean": asdict(cleaned.stats),
            "durationMs": round((time.perf_counter() - started) * 1000, 1),
        }

    async def search(self, request: RagSearchRequest) -> dict[str, Any]:
        async with observe_span(
            "rag.search",
            as_type="retriever",
            input={"query": request.query, "baseIds": request.baseIds, "topK": request.topK},
            metadata={"collection": self.settings.qdrant_collection},
        ) as observation:
            result = await self._search_impl(request)
            observation.update(
                output={
                    "refused": bool(result.get("refused")),
                    "reason": result.get("reason"),
                    "citationCount": len(result.get("citations") or []),
                    "latencyMs": result.get("latencyMs"),
                    "debug": result.get("debug"),
                }
            )
            return result

    async def _search_impl(self, request: RagSearchRequest) -> dict[str, Any]:
        started = time.perf_counter()
        query = (request.query or "").strip()
        top_k = max(1, min(int(request.topK or self.settings.rag_top_k), 12))
        base_ids = [base_id for base_id in (request.baseIds or []) if base_id]
        debug: dict[str, Any] = {"bm25Hits": 0, "denseHits": 0, "warnings": []}

        if not query:
            return self._empty_result(
                query, top_k, started, refused=True, reason="empty_query", debug=debug
            )

        candidate_k = max(self.settings.rag_candidate_k, top_k * 4)
        query_tokens = set(keywords(query))

        bm25_hits: list[tuple[str, float]] = []
        try:
            bm25_hits = await asyncio.to_thread(
                self.db.bm25_search, query, base_ids or None, candidate_k
            )
        except Exception as exc:  # noqa: BLE001 - lexical failure degrades gracefully
            debug["warnings"].append(f"bm25 failed: {exc}")
        debug["bm25Hits"] = len(bm25_hits)

        dense_hits = []
        try:
            query_vector = await self.embedder.embed_query(query)
        except Exception as exc:  # noqa: BLE001 - run lexical-only when embedder is down
            debug["warnings"].append(f"embedding failed: {exc}")
            query_vector = None
        if query_vector is not None:
            try:
                dense_hits = await self.vector_index.search(
                    query_vector, base_ids or None, candidate_k
                )
            except Exception as exc:  # noqa: BLE001 - run lexical-only when qdrant is down
                debug["warnings"].append(f"vector search failed: {exc}")
        debug["denseHits"] = len(dense_hits)

        candidates: dict[str, _Candidate] = {}
        for rank, (chunk_id, _bm25_rank) in enumerate(bm25_hits, start=1):
            candidate = candidates.setdefault(chunk_id, _Candidate(chunk_id=chunk_id))
            candidate.bm25_rank = rank
            candidate.rrf += 1.0 / (self.settings.rag_rrf_k + rank)
        for rank, point in enumerate(dense_hits, start=1):
            chunk_id = str(point.id)
            candidate = candidates.setdefault(chunk_id, _Candidate(chunk_id=chunk_id))
            candidate.dense_rank = rank
            candidate.dense_score = float(point.score)
            if point.vector is not None and not isinstance(point.vector, dict):
                candidate.vector = [float(value) for value in point.vector]
            candidate.rrf += 1.0 / (self.settings.rag_rrf_k + rank)

        if not candidates:
            return self._empty_result(
                query, top_k, started, refused=True, reason="no_candidates", debug=debug
            )

        max_rrf = max(candidate.rrf for candidate in candidates.values())
        for candidate in candidates.values():
            candidate.rrf_norm = candidate.rrf / max_rrf if max_rrf > 0 else 0.0

        rows = await asyncio.to_thread(self.db.get_chunks, list(candidates))
        live: list[_Candidate] = []
        for chunk_id, candidate in candidates.items():
            row = rows.get(chunk_id)
            if row is None:
                continue
            candidate.row = row
            candidate.overlap = len(
                query_tokens & set(keywords(f"{row['heading_path']} {row['content']}".strip()))
            )
            live.append(candidate)

        if not live:
            return self._empty_result(
                query, top_k, started, refused=True, reason="no_candidates", debug=debug
            )

        max_dense = max(
            (candidate.dense_score for candidate in live if candidate.dense_score is not None),
            default=None,
        )
        debug["topDenseScore"] = round(max_dense, 4) if max_dense is not None else None
        min_vector = (
            request.minScore if request.minScore is not None else self.settings.rag_min_vector_score
        )
        vector_ok = max_dense is not None and max_dense >= min_vector
        lexical_strong = any(
            candidate.overlap >= self.settings.rag_min_query_overlap for candidate in live
        )
        if not vector_ok and not lexical_strong:
            return self._empty_result(
                query, top_k, started, refused=True, reason="no_relevant_evidence", debug=debug
            )

        live.sort(key=lambda candidate: candidate.rrf, reverse=True)
        pool = live[: max(top_k * 3, 10)]
        selected = await self._mmr_select(pool, top_k, debug)

        citations = []
        for candidate in selected:
            row = candidate.row
            content = str(row["content"])
            snippet = content if len(content) <= SNIPPET_CHARS else content[:SNIPPET_CHARS] + "…"
            citations.append(
                {
                    "id": candidate.chunk_id,
                    "chunkId": candidate.chunk_id,
                    "parentId": row["parent_id"],
                    "knowledgeBaseId": row["base_id"],
                    "knowledgeBaseName": row["base_name"],
                    "documentId": row["doc_id"],
                    "documentName": row["doc_name"],
                    "snippet": snippet,
                    "content": row["parent_content"] or content,
                    "headingPath": row["heading_path"],
                    "page": row["page"],
                    "source": "local",
                    "score": round(candidate.rrf_norm, 4),
                    "denseScore": (
                        round(candidate.dense_score, 4)
                        if candidate.dense_score is not None
                        else None
                    ),
                    "bm25Rank": candidate.bm25_rank,
                }
            )

        return {
            "query": query,
            "citations": citations,
            "refused": False,
            "reason": None,
            "latencyMs": round((time.perf_counter() - started) * 1000, 1),
            "debug": debug,
        }

    async def _mmr_select(
        self, pool: list[_Candidate], top_k: int, debug: dict[str, Any]
    ) -> list[_Candidate]:
        deduped: list[_Candidate] = []
        seen_hashes: set[str] = set()
        for candidate in pool:
            content_hash = str(candidate.row.get("content_hash") or "")
            if content_hash in seen_hashes:
                continue
            seen_hashes.add(content_hash)
            deduped.append(candidate)

        vectors = {
            candidate.chunk_id: candidate.vector
            for candidate in deduped
            if candidate.vector is not None
        }
        missing = [candidate.chunk_id for candidate in deduped if candidate.chunk_id not in vectors]
        if missing:
            try:
                vectors.update(await self.vector_index.fetch_vectors(missing))
            except Exception as exc:  # noqa: BLE001 - fall back to RRF order
                debug["warnings"].append(f"mmr vector fetch failed: {exc}")
        if any(candidate.chunk_id not in vectors for candidate in deduped):
            return deduped[:top_k]

        lam = self.settings.rag_mmr_lambda
        selected: list[_Candidate] = []
        remaining = list(deduped)
        while remaining and len(selected) < top_k:
            if not selected:
                best = remaining[0]
            else:
                best = max(
                    remaining,
                    key=lambda candidate: (
                        lam * candidate.rrf_norm
                        - (1 - lam)
                        * max(
                            _cosine(
                                vectors[candidate.chunk_id],
                                vectors[chosen.chunk_id],
                            )
                            for chosen in selected
                        )
                    ),
                )
            selected.append(best)
            remaining.remove(best)
        return selected

    @staticmethod
    def _empty_result(
        query: str,
        top_k: int,
        started: float,
        *,
        refused: bool,
        reason: str | None,
        debug: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "query": query,
            "citations": [],
            "refused": refused,
            "reason": reason,
            "topK": top_k,
            "latencyMs": round((time.perf_counter() - started) * 1000, 1),
            "debug": debug,
        }


def create_qdrant_client(settings: Settings) -> AsyncQdrantClient:
    """按 QDRANT_MODE 创建 Qdrant 客户端：local（本地文件模式）或 server（Docker/远程）。"""
    mode = (settings.qdrant_mode or "server").strip().lower()
    if mode == "local":
        local_path = settings.qdrant_local_path
        if not local_path.is_absolute():
            local_path = settings.agent_data_dir / local_path
        local_path.mkdir(parents=True, exist_ok=True)
        return AsyncQdrantClient(path=str(local_path))
    return AsyncQdrantClient(url=settings.qdrant_url, timeout=15)


def create_rag_service(settings: Settings) -> RagService:
    embedder = OllamaEmbedder(
        base_url=settings.ollama_root,
        model=settings.agent_embedding_model,
        dim=settings.agent_embedding_dim,
        batch_size=settings.agent_embedding_batch_size,
        timeout_s=settings.agent_embedding_timeout_s,
    )
    qdrant = create_qdrant_client(settings)
    vector_index = VectorIndex(qdrant, settings.qdrant_collection, settings.agent_embedding_dim)
    return RagService(settings, embedder, vector_index, RagDatabase(settings.rag_db_path))


__all__ = [
    "Chunk",
    "RagDatabase",
    "RagError",
    "RagNotFoundError",
    "RagService",
    "RagUnavailableError",
    "RagValidationError",
    "create_rag_service",
    "merge_overlapping_chunks",
]
