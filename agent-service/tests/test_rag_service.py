from app.rag.models import RagIngestRequest, RagSearchRequest
from app.rag.service import merge_overlapping_chunks
from tests.fakes import FakeEmbedder, make_service

DOC_LESSON = """# 分数的意义

## 教学目标

学生能够理解分数表示整体与部分的关系，并能在具体情境中解释分子与分母的含义。教师应引导学生用图示、语言和算式多种方式表达理解。

## 教学活动

四人小组把一张纸平均分成四份，用其中三份表示自己的选择。学生需要说清谁被平均分、取了几份以及分数各部分表示什么。教师先追问学生的表示理由，再邀请同伴补充。
"""

DOC_QUESTION = """# 课堂提问

## 学生沉默后的追问

课堂提问后多名学生没有立即回应。教师把问题拆分为先找整体再看分成几份，并请学生用手势表示。随后一名学生能够说出分母表示平均分成的份数。
"""

DOC_OTHER_BASE = """# 实习反思

## 证据原因行动

反思先写清观察到的事实，再分析可能原因，最后提出下一次可验证的行动。不要只写课堂气氛不够活跃。
"""


def _request(doc_id: str, base_id: str, text: str, name: str = "") -> RagIngestRequest:
    return RagIngestRequest(
        baseId=base_id,
        baseName=f"知识库-{base_id}",
        documentId=doc_id,
        documentName=name or doc_id,
        text=text,
    )


async def test_ingest_creates_structure_and_hybrid_search_returns_parent_context(tmp_path):
    service = await make_service(tmp_path)
    result = await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON, "分数教案.md"))
    assert result["skipped"] is False
    assert result["parents"] >= 2
    assert result["children"] >= 2

    await service.ingest(_request("doc_question", "kb_1", DOC_QUESTION, "课堂提问.md"))
    await service.ingest(_request("doc_reflection", "kb_2", DOC_OTHER_BASE, "实习反思.md"))

    search = await service.search(
        RagSearchRequest(query="分数的意义教学目标是什么", baseIds=["kb_1"], topK=3)
    )
    assert search["refused"] is False
    assert search["citations"]
    top = search["citations"][0]
    assert top["documentId"] == "doc_lesson"
    assert top["knowledgeBaseName"] == "知识库-kb_1"
    assert "分数的意义" in top["headingPath"]
    assert len(top["content"]) >= len(top["snippet"])
    assert top["source"] == "local"
    assert all(citation["knowledgeBaseId"] == "kb_1" for citation in search["citations"])
    assert search["debug"]["bm25Hits"] > 0
    assert search["debug"]["denseHits"] > 0

    scoped = await service.search(
        RagSearchRequest(query="证据原因行动反思", baseIds=["kb_2"], topK=3)
    )
    assert scoped["citations"]
    assert all(citation["documentId"] == "doc_reflection" for citation in scoped["citations"])


async def test_reingest_skips_unchanged_and_replaces_changed(tmp_path):
    service = await make_service(tmp_path)
    first = await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON))
    again = await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON))
    assert first["skipped"] is False
    assert again["skipped"] is True

    changed_text = DOC_LESSON + "\n\n## 板书设计\n\n左侧写分数各部分名称，右侧画图表示整体与部分。"
    replaced = await service.ingest(_request("doc_lesson", "kb_1", changed_text))
    assert replaced["skipped"] is False
    assert replaced["children"] > first["children"]

    stats = await service.stats()
    assert stats["documents"] == 1
    assert stats["chunks"] == replaced["children"]
    assert stats["vectorPoints"] == replaced["children"]

    deleted = await service.delete_document("doc_lesson")
    assert deleted["deleted"] is True
    stats_after = await service.stats()
    assert stats_after["documents"] == 0
    assert stats_after["chunks"] == 0
    assert stats_after["vectorPoints"] == 0


async def test_unrelated_query_is_refused(tmp_path):
    service = await make_service(tmp_path)
    await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON))
    result = await service.search(
        RagSearchRequest(query="量子纠缠与暗物质隧穿实验", baseIds=["kb_1"])
    )
    assert result["refused"] is True
    assert result["reason"] == "no_relevant_evidence"
    assert result["citations"] == []


async def test_embedding_failure_degrades_to_bm25_only(tmp_path):
    embedder = FakeEmbedder()
    service = await make_service(tmp_path, embedder=embedder)
    await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON))

    embedder.fail = True
    result = await service.search(
        RagSearchRequest(query="分数的意义教学目标", baseIds=["kb_1"], topK=3)
    )
    assert result["refused"] is False
    assert result["citations"]
    assert result["debug"]["denseHits"] == 0
    assert any("embedding failed" in warning for warning in result["debug"]["warnings"])


async def test_vector_search_failure_degrades_to_bm25_only(tmp_path):
    service = await make_service(tmp_path)
    await service.ingest(_request("doc_lesson", "kb_1", DOC_LESSON))

    async def broken_search(*_args, **_kwargs):
        raise RuntimeError("qdrant down")

    service.vector_index.search = broken_search  # type: ignore[method-assign]
    result = await service.search(
        RagSearchRequest(query="教学活动平均分成四份", baseIds=["kb_1"], topK=3)
    )
    assert result["refused"] is False
    assert result["citations"]
    assert result["debug"]["denseHits"] == 0
    assert any("vector search failed" in warning for warning in result["debug"]["warnings"])


async def test_empty_query_is_refused_without_calling_dependences(tmp_path):
    service = await make_service(tmp_path)
    result = await service.search(RagSearchRequest(query="   "))
    assert result["refused"] is True
    assert result["reason"] == "empty_query"


def test_merge_overlapping_chunks_reconstructs_text():
    chunks = ["ABCDEFGHIJ", "EFGHIJKLMN", "IJKLMNOPQR"]
    merged = merge_overlapping_chunks(chunks)
    assert merged == "ABCDEFGHIJKLMNOPQR"
    assert merge_overlapping_chunks(["第一段文字", "第二段文字"]) == "第一段文字 第二段文字"
