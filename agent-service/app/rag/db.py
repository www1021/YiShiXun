"""SQLite storage for cleaned chunks, parents and a BM25 (FTS5) index.

Chinese text is pre-segmented with jieba before being written to FTS5 so
`unicode61` sees real tokens instead of one long Han-script token per line.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import jieba

from .chunk import Chunk

jieba.setLogLevel(logging.WARNING)

STOPWORDS = frozenset(
    [
        "的",
        "了",
        "是",
        "和",
        "在",
        "与",
        "及",
        "或",
        "等",
        "把",
        "被",
        "就",
        "也",
        "都",
        "而",
        "之",
        "其",
        "吗",
        "呢",
        "吧",
        "啊",
        "呀",
        "着",
        "过",
        "我",
        "你",
        "他",
        "她",
        "它",
        "我们",
        "你们",
        "他们",
        "这",
        "那",
        "一个",
        "一种",
        "如何",
        "什么",
        "怎么",
        "为什么",
        "请",
        "请问",
        "帮我",
        "一下",
        "可以",
        "是否",
        "有",
        "没有",
        "对",
        "为",
        "以",
        "于",
        "中",
        "上",
        "下",
    ]
)
TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]")


def tokenize(text: str, *, drop_stopwords: bool = True) -> list[str]:
    tokens: list[str] = []
    for raw in jieba.lcut_for_search(text or ""):
        token = raw.strip().lower()
        if not token or not TOKEN_RE.search(token):
            continue
        if drop_stopwords and token in STOPWORDS:
            continue
        tokens.append(token)
    return tokens


def keywords(text: str) -> list[str]:
    return list(dict.fromkeys(token for token in tokenize(text) if len(token) >= 2))


def _fts_quote(token: str) -> str:
    return '"' + token.replace('"', '""') + '"'


class RagDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._initialize()

    def _initialize(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS rag_documents (
                  doc_id TEXT PRIMARY KEY,
                  base_id TEXT NOT NULL,
                  base_name TEXT NOT NULL DEFAULT '',
                  doc_name TEXT NOT NULL DEFAULT '',
                  content_hash TEXT NOT NULL,
                  metadata TEXT NOT NULL DEFAULT '{}',
                  chunk_count INTEGER NOT NULL DEFAULT 0,
                  parent_count INTEGER NOT NULL DEFAULT 0,
                  ingested_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rag_parents (
                  id TEXT PRIMARY KEY,
                  doc_id TEXT NOT NULL,
                  base_id TEXT NOT NULL,
                  chunk_index INTEGER NOT NULL,
                  content TEXT NOT NULL,
                  heading_path TEXT NOT NULL DEFAULT '',
                  page INTEGER,
                  content_hash TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rag_chunks (
                  id TEXT PRIMARY KEY,
                  doc_id TEXT NOT NULL,
                  base_id TEXT NOT NULL,
                  parent_id TEXT NOT NULL,
                  chunk_index INTEGER NOT NULL,
                  content TEXT NOT NULL,
                  heading_path TEXT NOT NULL DEFAULT '',
                  page INTEGER,
                  content_hash TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS rag_chunks_fts USING fts5(
                  chunk_id UNINDEXED,
                  doc_id UNINDEXED,
                  base_id UNINDEXED,
                  tokens,
                  tokenize = 'unicode61'
                );

                CREATE INDEX IF NOT EXISTS idx_rag_chunks_doc ON rag_chunks(doc_id);
                CREATE INDEX IF NOT EXISTS idx_rag_chunks_base ON rag_chunks(base_id);
                CREATE INDEX IF NOT EXISTS idx_rag_parents_doc ON rag_parents(doc_id);
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_document(self, doc_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM rag_documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
        return dict(row) if row is not None else None

    def replace_document(
        self,
        *,
        document: dict[str, Any],
        parents: list[Chunk],
        children: list[Chunk],
    ) -> None:
        doc_id = document["doc_id"]
        base_id = document["base_id"]
        with self._lock, self._conn:
            self._conn.execute("DELETE FROM rag_chunks_fts WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM rag_parents WHERE doc_id = ?", (doc_id,))
            self._conn.executemany(
                """
                INSERT INTO rag_parents
                  (id, doc_id, base_id, chunk_index, content, heading_path, page, content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        parent.id,
                        doc_id,
                        base_id,
                        parent.chunk_index,
                        parent.content,
                        parent.heading_path,
                        parent.page,
                        parent.content_hash,
                    )
                    for parent in parents
                ],
            )
            self._conn.executemany(
                """
                INSERT INTO rag_chunks
                  (id, doc_id, base_id, parent_id, chunk_index, content, heading_path, page,
                   content_hash)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        child.id,
                        doc_id,
                        base_id,
                        child.parent_id,
                        child.chunk_index,
                        child.content,
                        child.heading_path,
                        child.page,
                        child.content_hash,
                    )
                    for child in children
                ],
            )
            self._conn.executemany(
                "INSERT INTO rag_chunks_fts (chunk_id, doc_id, base_id, tokens) VALUES (?, ?, ?, ?)",
                [
                    (
                        child.id,
                        doc_id,
                        base_id,
                        " ".join(tokenize(f"{child.heading_path} {child.content}".strip())),
                    )
                    for child in children
                ],
            )
            self._conn.execute(
                """
                INSERT INTO rag_documents
                  (doc_id, base_id, base_name, doc_name, content_hash, metadata,
                   chunk_count, parent_count, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                  base_id = excluded.base_id,
                  base_name = excluded.base_name,
                  doc_name = excluded.doc_name,
                  content_hash = excluded.content_hash,
                  metadata = excluded.metadata,
                  chunk_count = excluded.chunk_count,
                  parent_count = excluded.parent_count,
                  ingested_at = excluded.ingested_at
                """,
                (
                    doc_id,
                    base_id,
                    document["base_name"],
                    document["doc_name"],
                    document["content_hash"],
                    document["metadata"],
                    len(children),
                    len(parents),
                    document["ingested_at"],
                ),
            )

    def delete_document(self, doc_id: str) -> bool:
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT 1 FROM rag_documents WHERE doc_id = ?", (doc_id,)
            ).fetchone()
            self._conn.execute("DELETE FROM rag_chunks_fts WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM rag_chunks WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM rag_parents WHERE doc_id = ?", (doc_id,))
            self._conn.execute("DELETE FROM rag_documents WHERE doc_id = ?", (doc_id,))
        return existing is not None

    def bm25_search(
        self, query: str, base_ids: list[str] | None, limit: int
    ) -> list[tuple[str, float]]:
        tokens = list(dict.fromkeys(tokenize(query)))[:16]
        if not tokens:
            return []
        match_expression = " OR ".join(_fts_quote(token) for token in tokens)
        sql = (
            "SELECT chunk_id, bm25(rag_chunks_fts) AS rank FROM rag_chunks_fts "
            "WHERE rag_chunks_fts MATCH ?"
        )
        params: list[Any] = [match_expression]
        if base_ids:
            placeholders = ",".join("?" for _ in base_ids)
            sql += f" AND base_id IN ({placeholders})"
            params.extend(base_ids)
        sql += " ORDER BY rank LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [(str(row["chunk_id"]), float(row["rank"])) for row in rows]

    def get_chunks(self, chunk_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        ids = list(dict.fromkeys(chunk_ids))
        if not ids:
            return {}
        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for start in range(0, len(ids), 200):
                batch = ids[start : start + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = self._conn.execute(
                    f"""
                    SELECT c.id, c.doc_id, c.base_id, c.parent_id, c.chunk_index, c.content,
                           c.heading_path, c.page, c.content_hash, d.doc_name, d.base_name,
                           p.content AS parent_content
                    FROM rag_chunks c
                    JOIN rag_documents d ON d.doc_id = c.doc_id
                    LEFT JOIN rag_parents p ON p.id = c.parent_id
                    WHERE c.id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for row in rows:
                    item = dict(row)
                    result[str(item["id"])] = item
        return result

    def stats(self) -> dict[str, int]:
        with self._lock:
            documents = self._conn.execute("SELECT COUNT(*) FROM rag_documents").fetchone()[0]
            chunks = self._conn.execute("SELECT COUNT(*) FROM rag_chunks").fetchone()[0]
            parents = self._conn.execute("SELECT COUNT(*) FROM rag_parents").fetchone()[0]
        return {"documents": int(documents), "chunks": int(chunks), "parents": int(parents)}

    def list_documents(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT doc_id, base_id, base_name, doc_name, chunk_count, ingested_at "
                "FROM rag_documents ORDER BY ingested_at"
            ).fetchall()
        return [dict(row) for row in rows]
