"""Langfuse Datasets：把 RAG 黄金集同步为 dataset，并跑一次带评分的 experiment。

需要配置 LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY；`--run` 还需要 Ollama + Qdrant 可用。
未配置 Langfuse key 时直接提示并退出（不会发起网络请求）。

用法（仓库根目录）：
    uv run --directory agent-service python scripts/langfuse_datasets.py --sync
    uv run --directory agent-service python scripts/langfuse_datasets.py --run
    uv run --directory agent-service python scripts/langfuse_datasets.py --sync --run
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings, get_settings  # noqa: E402
from app.observability import (  # noqa: E402
    flush_observability,
    get_langfuse_client,
    init_observability,
)
from app.rag.models import RagSearchRequest  # noqa: E402
from app.rag.service import create_rag_service  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_GOLDEN = REPO_ROOT / "evals" / "rag_golden.jsonl"


def load_golden(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def sync_dataset(client: Any, dataset_name: str, rows: list[dict[str, Any]]) -> None:
    try:
        client.create_dataset(
            name=dataset_name,
            description="YiShiXun RAG 黄金集（24 条：18 条可答 + 6 条应拒答）",
            metadata={"source": "evals/rag_golden.jsonl"},
        )
    except Exception as exc:  # noqa: BLE001 - dataset 可能已存在
        print(f"[langfuse] create_dataset skipped: {exc}")
    for row in rows:
        client.create_dataset_item(
            dataset_name=dataset_name,
            id=str(row["id"]),
            input={"query": row["query"], "id": row["id"]},
            expected_output={
                "expectedDocIds": list(row.get("expected_doc_ids") or []),
                "unanswerable": bool(row.get("unanswerable")),
            },
            metadata={"source": "evals/rag_golden.jsonl"},
        )
    print(f"[langfuse] synced {len(rows)} items to dataset '{dataset_name}'")


def _evaluator(*, output: dict[str, Any], expected_output: dict[str, Any] | None, **_: Any):
    expected_output = expected_output or {}
    if expected_output.get("unanswerable"):
        refused = bool(output.get("refused"))
        return [
            {
                "name": "refusal_correct",
                "value": refused,
                "comment": "无答案问题应拒答" if refused else "无答案问题未拒答",
            }
        ]
    expected_ids = list(expected_output.get("expectedDocIds") or [])
    got_ids = list(output.get("documentIds") or [])
    hit = any(doc_id in set(got_ids) for doc_id in expected_ids)
    return [
        {
            "name": "retrieval_hit@5",
            "value": hit,
            "comment": f"expected={expected_ids} got={got_ids[:5]}",
        }
    ]


async def run_experiment(
    client: Any, dataset_name: str, settings: Settings, run_name: str
) -> dict[str, Any]:
    dataset = client.get_dataset(dataset_name)
    items = list(getattr(dataset, "items", None) or [])
    if not items:
        raise SystemExit(f"dataset '{dataset_name}' has no items; run with --sync first")
    rag = create_rag_service(settings)

    async def task(*, item: Any, **_: Any) -> dict[str, Any]:
        payload = item.input if isinstance(item.input, dict) else {"query": str(item.input)}
        result = await rag.search(
            RagSearchRequest(query=str(payload.get("query") or ""), topK=5)
        )
        return {
            "refused": bool(result.get("refused")),
            "reason": result.get("reason"),
            "documentIds": [
                citation.get("documentId") for citation in (result.get("citations") or [])
            ],
            "citationCount": len(result.get("citations") or []),
            "latencyMs": result.get("latencyMs"),
        }

    try:
        result = client.run_experiment(
            name="rag-search",
            run_name=run_name,
            description="RAG 2.0 混合检索（BM25 + bge-m3 + RRF + MMR + 拒答）黄金集评测",
            data=items,
            task=task,
            evaluators=[_evaluator],
            max_concurrency=1,
            metadata={
                "generatorModel": settings.ollama_model,
                "embeddingModel": settings.agent_embedding_model,
                "topK": "5",
            },
        )
        if hasattr(result, "__await__"):
            result = await result
    finally:
        await rag.close()

    summary: dict[str, Any] = {}
    if hasattr(result, "format"):
        print(result.format())
    for attr in ("evaluations", "scores", "summary"):
        value = getattr(result, attr, None)
        if value is not None:
            summary[attr] = value
    print(f"[langfuse] experiment finished, run_name={run_name}")
    return summary


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", default="yishixun-rag-golden")
    parser.add_argument("--golden", default=str(DEFAULT_GOLDEN))
    parser.add_argument("--sync", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument(
        "--run-name",
        default=f"rag-local-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}",
    )
    args = parser.parse_args()

    settings = get_settings()
    if not init_observability(settings):
        print("[langfuse] LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY 未配置，跳过 dataset 同步与实验")
        return
    client = get_langfuse_client()
    if client is None:
        print("[langfuse] client unavailable")
        return
    try:
        if args.sync:
            rows = load_golden(Path(args.golden))
            sync_dataset(client, args.dataset, rows)
        if args.run:
            await run_experiment(client, args.dataset, settings, args.run_name)
        if not args.sync and not args.run:
            print("nothing to do: pass --sync and/or --run")
    finally:
        flush_observability()


if __name__ == "__main__":
    asyncio.run(main())
