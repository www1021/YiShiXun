import os
import uuid

import pytest
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import PointStruct

from app.rag.vector import VectorIndex

INTEGRATION = os.environ.get("RAG_QDRANT_INTEGRATION") == "1"


@pytest.mark.skipif(not INTEGRATION, reason="set RAG_QDRANT_INTEGRATION=1 with Qdrant running")
async def test_real_qdrant_roundtrip():
    collection = f"yishixun_it_{uuid.uuid4().hex[:8]}"
    client = AsyncQdrantClient(
        url=os.environ.get("QDRANT_URL", "http://127.0.0.1:6333"), timeout=10
    )
    index = VectorIndex(client, collection, dim=4)
    try:
        await index.ensure_collection()
        await index.upsert(
            [
                PointStruct(
                    id="00000000-0000-0000-0000-000000000001",
                    vector=[1.0, 0.0, 0.0, 0.0],
                    payload={"doc_id": "doc_a", "base_id": "kb_1", "content": "分数的意义"},
                ),
                PointStruct(
                    id="00000000-0000-0000-0000-000000000002",
                    vector=[0.0, 1.0, 0.0, 0.0],
                    payload={"doc_id": "doc_b", "base_id": "kb_2", "content": "小数"},
                ),
            ]
        )
        assert await index.count() == 2

        hits = await index.search([1.0, 0.0, 0.0, 0.0], ["kb_1"], limit=5)
        assert len(hits) == 1
        assert str(hits[0].id).endswith("0001")
        assert hits[0].score == pytest.approx(1.0)
        assert hits[0].payload["doc_id"] == "doc_a"

        vectors = await index.fetch_vectors(["00000000-0000-0000-0000-000000000002"])
        assert vectors["00000000-0000-0000-0000-000000000002"] == [0.0, 1.0, 0.0, 0.0]

        await index.delete_document("doc_a")
        assert await index.count() == 1
    finally:
        await client.delete_collection(collection)
        await client.close()
