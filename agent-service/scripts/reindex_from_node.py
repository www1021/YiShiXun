"""Re-index every document from the Node knowledge DB into the Python RAG index.

Usage (from repository root):
    uv run --directory agent-service python scripts/reindex_from_node.py
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import get_settings  # noqa: E402
from app.rag.service import create_rag_service  # noqa: E402


async def main() -> int:
    settings = get_settings()
    service = create_rag_service(settings)
    try:
        summary = await service.reindex_from_node()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0 if summary["ok"] == summary["total"] else 1
    finally:
        await service.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
