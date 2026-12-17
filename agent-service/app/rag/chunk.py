"""Structure-aware parent/child chunking.

- Headings (markdown `#`) build a heading path and start a new parent section.
- Paragraphs accumulate into parent chunks up to `parent_size` chars.
- Tables become standalone parents; oversized tables repeat their header row
  and are split by rows.
- Children are sentence-packed slices (~`child_size` chars) with sentence-level
  overlap, used for retrieval; the parent chunk is returned as context
  (small-to-big).
"""

from __future__ import annotations

import hashlib
import re
import uuid
from dataclasses import dataclass

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
TABLE_LINE_RE = re.compile(r"^\s*\|.*\|\s*$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")
SENTENCE_RE = re.compile(r"[^。！？!?；;\n]+(?:[。！？!?；;]+|\n+|$)")
MIN_CHUNK_CHARS = 12


@dataclass(frozen=True)
class Chunk:
    id: str
    doc_id: str
    parent_id: str | None
    chunk_index: int
    content: str
    heading_path: str
    page: int | None
    content_hash: str
    kind: str = "child"


@dataclass
class ChunkPlan:
    parents: list[Chunk]
    children: list[Chunk]


def _hash(content: str) -> str:
    return hashlib.sha1(content.encode("utf-8")).hexdigest()


def split_sentences(text: str) -> list[str]:
    sentences = [match.strip() for match in SENTENCE_RE.findall(text) if match.strip()]
    return sentences or ([text.strip()] if text.strip() else [])


def _hard_split(sentence: str, size: int) -> list[str]:
    return [sentence[i : i + size] for i in range(0, len(sentence), size)] or [sentence]


def split_into_children(text: str, child_size: int, overlap_chars: int) -> list[str]:
    sentences: list[str] = []
    for sentence in split_sentences(text):
        if len(sentence) > child_size:
            sentences.extend(_hard_split(sentence, child_size))
        else:
            sentences.append(sentence)

    chunks: list[str] = []
    start = 0
    total = len(sentences)
    while start < total:
        end = start
        length = 0
        while end < total and (length + len(sentences[end]) <= child_size or end == start):
            length += len(sentences[end])
            end += 1
        chunk = "".join(sentences[start:end]).strip()
        if len(chunk) >= MIN_CHUNK_CHARS:
            chunks.append(chunk)
        if end >= total:
            break
        back = end
        overlap = 0
        while back - 1 > start and overlap + len(sentences[back - 1]) <= overlap_chars:
            back -= 1
            overlap += len(sentences[back])
        start = back if back > start else end
    return chunks


def _split_table_rows(content: str, max_size: int) -> list[str]:
    lines = [line for line in content.split("\n") if line.strip()]
    if len(lines) <= 2:
        return [content]
    header = lines[:2] if TABLE_SEP_RE.match(lines[1].strip()) else lines[:1]
    body = lines[len(header) :]
    header_text = "\n".join(header)
    if len(header_text) >= max_size:
        return _hard_split(content, max_size)
    pieces: list[str] = []
    current: list[str] = []
    current_size = len(header_text)
    for row in body:
        if current and current_size + len(row) + 1 > max_size:
            pieces.append(header_text + "\n" + "\n".join(current))
            current = []
            current_size = len(header_text)
        current.append(row)
        current_size += len(row) + 1
    if current:
        pieces.append(header_text + "\n" + "\n".join(current))
    return pieces or [content]


def chunk_document(
    doc_id: str,
    text: str,
    *,
    parent_size: int = 1200,
    child_size: int = 400,
    overlap_ratio: float = 0.15,
) -> ChunkPlan:
    parent_size = max(200, parent_size)
    child_size = max(80, min(child_size, parent_size))
    overlap_chars = int(child_size * max(0.0, min(overlap_ratio, 0.5)))

    pages = text.split("\f") if "\f" in text else [text]
    has_page_numbers = len(pages) > 1

    heading_stack: list[tuple[int, str]] = []
    raw_parents: list[dict[str, object]] = []
    buffer: list[str] = []
    buffer_len = 0
    buffer_page: int | None = None
    buffer_heading = ""

    def current_heading() -> str:
        return " > ".join(title for _, title in heading_stack)

    def flush_buffer() -> None:
        nonlocal buffer, buffer_len, buffer_page, buffer_heading
        if buffer:
            content = "\n\n".join(buffer).strip()
            if len(content) >= MIN_CHUNK_CHARS:
                raw_parents.append(
                    {
                        "content": content,
                        "heading_path": buffer_heading,
                        "page": buffer_page,
                        "table": False,
                    }
                )
        buffer = []
        buffer_len = 0
        buffer_page = None
        buffer_heading = ""

    def add_paragraph(content: str, page: int | None, heading: str) -> None:
        nonlocal buffer_len, buffer_page, buffer_heading
        content = content.strip()
        if not content:
            return
        pieces = (
            split_into_children(content, parent_size, 0)
            if len(content) > parent_size
            else [content]
        )
        for piece in pieces:
            if not buffer:
                buffer_page = page
                buffer_heading = heading
            if buffer and buffer_len + len(piece) > parent_size:
                flush_buffer()
                buffer_page = page
                buffer_heading = heading
            buffer.append(piece)
            buffer_len += len(piece) + 2

    def add_table(content: str, page: int | None, heading: str) -> None:
        content = content.strip()
        if len(content) < 6:
            return
        flush_buffer()
        for piece in _split_table_rows(content, parent_size):
            raw_parents.append(
                {"content": piece, "heading_path": heading, "page": page, "table": True}
            )

    for page_index, page_text in enumerate(pages):
        page = page_index + 1 if has_page_numbers else None
        if page_index > 0:
            flush_buffer()
        lines = page_text.split("\n")
        paragraph_lines: list[str] = []
        table_lines: list[str] = []

        def flush_paragraph_lines() -> None:
            nonlocal paragraph_lines
            if paragraph_lines:
                add_paragraph("\n".join(paragraph_lines), page, current_heading())
                paragraph_lines = []

        def flush_table_lines() -> None:
            nonlocal table_lines
            if table_lines:
                add_table("\n".join(table_lines), page, current_heading())
                table_lines = []

        for line in lines:
            stripped = line.strip()
            if not stripped:
                flush_paragraph_lines()
                flush_table_lines()
                continue
            heading_match = HEADING_RE.match(stripped)
            if heading_match:
                flush_paragraph_lines()
                flush_table_lines()
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                while heading_stack and heading_stack[-1][0] >= level:
                    heading_stack.pop()
                heading_stack.append((level, title))
                flush_buffer()
                continue
            if TABLE_LINE_RE.match(line) or TABLE_SEP_RE.match(stripped):
                flush_paragraph_lines()
                table_lines.append(stripped)
                continue
            flush_table_lines()
            paragraph_lines.append(stripped)

        flush_paragraph_lines()
        flush_table_lines()

    flush_buffer()

    parents: list[Chunk] = []
    children: list[Chunk] = []
    child_index = 0
    for parent_index, item in enumerate(raw_parents):
        content = str(item["content"])
        if len(content) < MIN_CHUNK_CHARS:
            continue
        parent_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"yishixun:{doc_id}:p{parent_index}"))
        parents.append(
            Chunk(
                id=parent_id,
                doc_id=doc_id,
                parent_id=None,
                chunk_index=parent_index,
                content=content,
                heading_path=str(item["heading_path"]),
                page=item["page"],  # type: ignore[arg-type]
                content_hash=_hash(content),
                kind="parent",
            )
        )
        pieces = (
            _split_table_rows(content, child_size)
            if item["table"]
            else split_into_children(content, child_size, overlap_chars)
        )
        for piece in pieces:
            child_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"yishixun:{doc_id}:c{child_index}"))
            children.append(
                Chunk(
                    id=child_id,
                    doc_id=doc_id,
                    parent_id=parent_id,
                    chunk_index=child_index,
                    content=piece,
                    heading_path=str(item["heading_path"]),
                    page=item["page"],  # type: ignore[arg-type]
                    content_hash=_hash(piece),
                    kind="child",
                )
            )
            child_index += 1

    return ChunkPlan(parents=parents, children=children)
