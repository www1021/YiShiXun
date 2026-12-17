"""Offline RAG evaluation: baseline (fixed-window + BM25) vs hybrid pipeline.

Corpus: sections (H2) of the repository's Chinese docs, rebuilt deterministically.
Golden set: evals/rag_golden.jsonl (answerable + unanswerable queries).
Uses the real local Ollama bge-m3 embedder and the real Qdrant server, in an
isolated collection/data dir that is removed after the run.

Usage (from repository root):
    uv run --directory agent-service python scripts/rag_eval.py
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import re
import statistics
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from qdrant_client import AsyncQdrantClient  # noqa: E402

from app.config import get_settings  # noqa: E402
from app.rag.chunk import Chunk  # noqa: E402
from app.rag.db import RagDatabase  # noqa: E402
from app.rag.embeddings import OllamaEmbedder  # noqa: E402
from app.rag.models import RagIngestRequest, RagSearchRequest  # noqa: E402
from app.rag.service import RagService  # noqa: E402
from app.rag.vector import VectorIndex  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SOURCES = [
    "README.md",
    "docs/design.md",
    "docs/requirements.md",
    "docs/agent-upgrade-plan.md",
    "evals/README.md",
]
DEFAULT_QUERIES = REPO_ROOT / "evals" / "rag_golden.jsonl"
TOP_K = 5
BASELINE_CHUNK_SIZE = 900
BASELINE_OVERLAP = 140


def _file_key(rel_path: str) -> str:
    path = Path(rel_path)
    if path.parent.as_posix() in ("", ".") or path.parent.name == "docs":
        return path.stem
    return f"{path.parent.name}-{path.stem}"


def build_corpus(sources: list[str]) -> list[dict[str, str]]:
    docs: list[dict[str, str]] = []
    for rel_path in sources:
        text = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        h1_match = re.search(r"(?m)^# (.+)$", text)
        h1_title = h1_match.group(1).strip() if h1_match else rel_path
        parts = re.split(r"(?m)^## ", text)
        sections = parts[1:] if len(parts) > 1 else [text]
        for index, section in enumerate(sections, start=1):
            heading = section.splitlines()[0].strip()
            docs.append(
                {
                    "documentId": f"sec:{_file_key(rel_path)}:{index:02d}",
                    "documentName": f"{rel_path} · {heading}",
                    "heading": heading,
                    "text": f"# {h1_title}\n\n## {section}".strip(),
                }
            )
    return docs


def _legacy_chunk_pairs(doc_id: str, text: str) -> list[tuple[Chunk, Chunk]]:
    normalized = re.sub(r"\s+", " ", text).strip()
    pieces: list[str] = []
    step = BASELINE_CHUNK_SIZE - BASELINE_OVERLAP
    for start in range(0, len(normalized), step):
        piece = normalized[start : start + BASELINE_CHUNK_SIZE].strip()
        if len(piece) > 30:
            pieces.append(piece)
    pairs: list[tuple[Chunk, Chunk]] = []
    for index, piece in enumerate(pieces):
        content_hash = hashlib.sha1(piece.encode("utf-8")).hexdigest()
        parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"baseline:{doc_id}:p{index}"))
        parent = Chunk(
            id=parent_id,
            doc_id=doc_id,
            parent_id=None,
            chunk_index=index,
            content=piece,
            heading_path="",
            page=None,
            content_hash=content_hash,
            kind="parent",
        )
        child = Chunk(
            id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"baseline:{doc_id}:c{index}")),
            doc_id=doc_id,
            parent_id=parent_id,
            chunk_index=index,
            content=piece,
            heading_path="",
            page=None,
            content_hash=content_hash,
            kind="child",
        )
        pairs.append((parent, child))
    return pairs


def build_baseline_db(db_path: Path, corpus: list[dict[str, str]]) -> RagDatabase:
    db = RagDatabase(db_path)
    for doc in corpus:
        normalized = re.sub(r"\s+", " ", doc["text"]).strip()
        pairs = _legacy_chunk_pairs(doc["documentId"], doc["text"])
        if not pairs:
            continue
        db.replace_document(
            document={
                "doc_id": doc["documentId"],
                "base_id": "eval",
                "base_name": "eval",
                "doc_name": doc["documentName"],
                "content_hash": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
                "metadata": "{}",
                "ingested_at": datetime.now(timezone.utc).isoformat(),
            },
            parents=[parent for parent, _ in pairs],
            children=[child for _, child in pairs],
        )
    return db


def baseline_search(db: RagDatabase, query: str, top_k: int = TOP_K) -> tuple[list[str], bool]:
    hits = db.bm25_search(query, None, top_k * 3)
    if not hits:
        return [], True
    rows = db.get_chunks([chunk_id for chunk_id, _ in hits])
    ranked: list[str] = []
    for chunk_id, _ in hits:
        row = rows.get(chunk_id)
        if row is None:
            continue
        doc_id = str(row["doc_id"])
        if doc_id not in ranked:
            ranked.append(doc_id)
        if len(ranked) >= top_k:
            break
    return ranked, False


def recall_at(ranked: list[str], expected: list[str], k: int) -> float:
    return 1.0 if set(ranked[:k]) & set(expected) else 0.0


def mrr_at(ranked: list[str], expected: list[str], k: int) -> float:
    for index, doc_id in enumerate(ranked[:k], start=1):
        if doc_id in expected:
            return 1.0 / index
    return 0.0


def ndcg_at(ranked: list[str], expected: list[str], k: int) -> float:
    dcg = 0.0
    for index, doc_id in enumerate(ranked[:k], start=1):
        if doc_id in expected:
            dcg += 1.0 / math.log2(index + 1)
    ideal_hits = min(len(set(expected)), k)
    idcg = sum(1.0 / math.log2(index + 1) for index in range(1, ideal_hits + 1))
    return dcg / idcg if idcg else 0.0


async def run_hybrid(
    corpus: list[dict[str, str]], queries: list[dict], work_dir: Path
) -> tuple[list[dict], dict]:
    settings = get_settings()
    run_id = uuid.uuid4().hex[:8]
    collection = f"yishixun_eval_{run_id}"
    db = RagDatabase(work_dir / "rag.db")
    qdrant = AsyncQdrantClient(url=settings.qdrant_url, timeout=30)
    embedder = OllamaEmbedder(
        base_url=settings.ollama_root,
        model=settings.agent_embedding_model,
        dim=settings.agent_embedding_dim,
        batch_size=settings.agent_embedding_batch_size,
        timeout_s=settings.agent_embedding_timeout_s,
    )
    service = RagService(
        settings, embedder, VectorIndex(qdrant, collection, settings.agent_embedding_dim), db
    )
    per_query: list[dict] = []
    ingest_started = time.perf_counter()
    try:
        for doc in corpus:
            await service.ingest(
                RagIngestRequest(
                    baseId="eval",
                    baseName="eval",
                    documentId=doc["documentId"],
                    documentName=doc["documentName"],
                    text=doc["text"],
                )
            )
        ingest_seconds = time.perf_counter() - ingest_started
        stats = await service.stats()

        for query in queries:
            result = await service.search(
                RagSearchRequest(query=query["query"], baseIds=["eval"], topK=TOP_K)
            )
            ranked: list[str] = []
            for citation in result["citations"]:
                doc_id = citation["documentId"]
                if doc_id not in ranked:
                    ranked.append(doc_id)
            top_debug = result["debug"]
            per_query.append(
                {
                    "id": query["id"],
                    "query": query["query"],
                    "unanswerable": bool(query.get("unanswerable")),
                    "expected_doc_ids": query.get("expected_doc_ids", []),
                    "refused": bool(result["refused"]),
                    "reason": result["reason"],
                    "ranked_doc_ids": ranked,
                    "top_dense_score": top_debug.get("topDenseScore"),
                    "latency_ms": result["latencyMs"],
                    "citations": [
                        {
                            "documentId": citation["documentId"],
                            "headingPath": citation["headingPath"],
                            "snippet": citation["snippet"][:120],
                            "score": citation["score"],
                            "denseScore": citation["denseScore"],
                        }
                        for citation in result["citations"]
                    ],
                }
            )
        meta = {
            "collection": collection,
            "documents": stats["documents"],
            "chunks": stats["chunks"],
            "parents": stats["parents"],
            "vectorPoints": stats["vectorPoints"],
            "ingestSeconds": round(ingest_seconds, 2),
            "thresholds": {
                "minVectorScore": settings.rag_min_vector_score,
                "minQueryOverlap": settings.rag_min_query_overlap,
            },
        }
        return per_query, meta
    finally:
        await service.close()
        try:
            await qdrant.delete_collection(collection)
        except Exception:
            pass
        await qdrant.close()


def summarize(per_query: list[dict], mode: str) -> dict:
    answerable = [item for item in per_query if not item["unanswerable"]]
    unanswerable = [item for item in per_query if item["unanswerable"]]
    answered = [item for item in answerable if not item["refused"]]

    def avg(values: list[float]) -> float:
        return round(statistics.mean(values), 4) if values else 0.0

    return {
        "mode": mode,
        "answerableCount": len(answerable),
        "unanswerableCount": len(unanswerable),
        "recallAt3": avg([recall_at(item["ranked_doc_ids"], item["expected_doc_ids"], 3) for item in answerable]),
        "recallAt5": avg([recall_at(item["ranked_doc_ids"], item["expected_doc_ids"], 5) for item in answerable]),
        "mrrAt5": avg([mrr_at(item["ranked_doc_ids"], item["expected_doc_ids"], 5) for item in answerable]),
        "ndcgAt5": avg([ndcg_at(item["ranked_doc_ids"], item["expected_doc_ids"], 5) for item in answerable]),
        "falseRefusalRate": round(1 - len(answered) / len(answerable), 4) if answerable else 0.0,
        "unanswerableRefusalAccuracy": (
            round(sum(1 for item in unanswerable if item["refused"]) / len(unanswerable), 4)
            if unanswerable
            else 0.0
        ),
        "avgLatencyMs": avg([float(item["latency_ms"]) for item in per_query]),
    }


def markdown_report(baseline: dict, hybrid: dict, hybrid_meta: dict) -> str:
    def pct(value: float) -> str:
        return f"{value * 100:.1f}%"

    rows = [
        ("Recall@3", "recallAt3", pct),
        ("Recall@5", "recallAt5", pct),
        ("MRR@5", "mrrAt5", lambda v: f"{v:.3f}"),
        ("nDCG@5", "ndcgAt5", lambda v: f"{v:.3f}"),
        ("无答案拒答准确率", "unanswerableRefusalAccuracy", pct),
        ("有答案误拒率", "falseRefusalRate", pct),
    ]
    lines = [
        "| 指标 | 基线（固定窗口+BM25） | 新链路（结构切片+BM25+bge-m3+RRF） |",
        "|---|---|---|",
    ]
    for label, key, formatter in rows:
        lines.append(f"| {label} | {formatter(baseline[key])} | {formatter(hybrid[key])} |")
    lines.append(f"| 平均延迟(ms) | {baseline['avgLatencyMs']} | {hybrid['avgLatencyMs']} |")
    lines.append("")
    lines.append(
        f"语料：{hybrid_meta['documents']} 篇章节文档 / {hybrid_meta['chunks']} 个检索子块 / "
        f"{hybrid_meta['parents']} 个父块；向量点 {hybrid_meta['vectorPoints']}；索引耗时 "
        f"{hybrid_meta['ingestSeconds']}s；阈值 {hybrid_meta['thresholds']}"
    )
    return "\n".join(lines)


def load_queries(path: Path) -> list[dict]:
    queries: list[dict] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            queries.append(json.loads(line))
    return queries


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--queries", type=Path, default=DEFAULT_QUERIES)
    parser.add_argument(
        "--report",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "data" / "rag-eval-report.json",
    )
    parser.add_argument("--sources", nargs="*", default=DEFAULT_SOURCES)
    args = parser.parse_args()

    corpus = build_corpus(args.sources)
    queries = load_queries(args.queries)

    run_id = uuid.uuid4().hex[:8]
    work_dir = Path(__file__).resolve().parents[1] / "data" / "eval" / run_id
    work_dir.mkdir(parents=True, exist_ok=True)

    baseline_db = build_baseline_db(work_dir / "baseline.db", corpus)
    baseline_per_query: list[dict] = []
    try:
        for query in queries:
            started = time.perf_counter()
            ranked, refused = baseline_search(baseline_db, query["query"])
            baseline_per_query.append(
                {
                    "id": query["id"],
                    "query": query["query"],
                    "unanswerable": bool(query.get("unanswerable")),
                    "expected_doc_ids": query.get("expected_doc_ids", []),
                    "ranked_doc_ids": ranked,
                    "refused": refused,
                    "reason": "no_bm25_hit" if refused else None,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 2),
                }
            )
    finally:
        baseline_db.close()

    hybrid_per_query, hybrid_meta = await run_hybrid(corpus, queries, work_dir)

    baseline_summary = summarize(baseline_per_query, "baseline_bm25_fixed_window")
    hybrid_summary = summarize(hybrid_per_query, "hybrid_structure_bm25_bge_m3_rrf")
    report = {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "topK": TOP_K,
        "corpus": {"documents": len(corpus), "sources": args.sources, "queries": len(queries)},
        "hybridMeta": hybrid_meta,
        "summary": {"baseline": baseline_summary, "hybrid": hybrid_summary},
        "perQuery": {"baseline": baseline_per_query, "hybrid": hybrid_per_query},
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print(markdown_report(baseline_summary, hybrid_summary, hybrid_meta))
    print()
    print(f"Report: {args.report}")

    failures = [
        item
        for item in hybrid_per_query
        if (item["unanswerable"] and not item["refused"])
        or (
            not item["unanswerable"]
            and (
                item["refused"]
                or recall_at(item["ranked_doc_ids"], item["expected_doc_ids"], TOP_K) == 0
            )
        )
    ]
    if failures:
        print("\nHybrid failures:")
        for item in failures:
            print(
                f"  {item['id']} refused={item['refused']} reason={item['reason']} "
                f"expected={item['expected_doc_ids']} got={item['ranked_doc_ids'][:3]} "
                f"dense={item['top_dense_score']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
