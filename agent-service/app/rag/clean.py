"""Deterministic text cleaning for RAG ingestion (no LLM involved).

Steps: unicode normalization -> line-level whitespace cleanup -> drop page
numbers -> drop repeated page headers/footers -> drop exact/near-duplicate
long lines (SimHash) -> collapse blank lines. Page breaks (\\f) are preserved.
"""

from __future__ import annotations

import hashlib
import re
from collections import defaultdict
from dataclasses import dataclass

ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f\x7f]")
SPACES_RE = re.compile(r"[ \t\u3000]+")
BLANK_LINES_RE = re.compile(r"\n{3,}")
PAGE_NUMBER_RE = re.compile(
    r"^\s*(?:第\s*\d+\s*页(?:\s*[,，/]?\s*共\s*\d+\s*页)?|[-—–]?\s*\d{1,4}\s*[-—–]?|page\s*\d+(?:\s*(?:/|of)\s*\d+)?)\s*$",
    re.IGNORECASE,
)
MEANINGFUL_RE = re.compile(r"[\w\u4e00-\u9fff]")


@dataclass
class CleanStats:
    original_chars: int = 0
    cleaned_chars: int = 0
    removed_page_lines: int = 0
    removed_header_footer_lines: int = 0
    removed_duplicate_lines: int = 0
    removed_noise_lines: int = 0


@dataclass
class CleanedDocument:
    text: str
    stats: CleanStats


def _simhash64(text: str) -> int:
    compact = re.sub(r"\s+", "", text)
    grams = [compact[i : i + 3] for i in range(max(0, len(compact) - 2))] or [compact]
    vector = [0] * 64
    for gram in grams:
        digest = hashlib.blake2b(gram.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        for bit in range(64):
            vector[bit] += 1 if (value >> bit) & 1 else -1
    result = 0
    for bit in range(64):
        if vector[bit] > 0:
            result |= 1 << bit
    return result


def _hamming(left: int, right: int) -> int:
    return (left ^ right).bit_count()


def _find_repeated_headers(pages: list[list[str]]) -> set[str]:
    if len(pages) < 3:
        return set()
    pages_by_line: dict[str, set[int]] = defaultdict(set)
    for page_index, lines in enumerate(pages):
        non_empty = [line for line in lines if line]
        candidates = {*non_empty[:2], *non_empty[-2:]}
        for line in candidates:
            if 1 <= len(line) <= 40:
                pages_by_line[line].add(page_index)
    total_pages = len(pages)
    return {
        line
        for line, page_ids in pages_by_line.items()
        if len(page_ids) >= 3 and len(page_ids) >= total_pages * 0.6
    }


def clean_document(raw: str) -> CleanedDocument:
    stats = CleanStats(original_chars=len(raw or ""))
    if not raw or not raw.strip():
        return CleanedDocument(text="", stats=stats)

    text = raw.replace("\r\n", "\n").replace("\r", "\n")
    text = ZERO_WIDTH_RE.sub("", text)
    text = CONTROL_RE.sub("", text)

    raw_pages = text.split("\f")
    page_lines = [
        [SPACES_RE.sub(" ", line).strip() for line in page.split("\n")] for page in raw_pages
    ]
    repeated_headers = _find_repeated_headers(page_lines)

    seen_lines: set[str] = set()
    recent_simhashes: list[int] = []
    kept_pages: list[str] = []

    for lines in page_lines:
        kept: list[str] = []
        blank_run = 0
        for line in lines:
            if not line:
                blank_run += 1
                if blank_run == 1:
                    kept.append("")
                continue
            blank_run = 0

            if PAGE_NUMBER_RE.match(line):
                stats.removed_page_lines += 1
                continue
            if line in repeated_headers:
                stats.removed_header_footer_lines += 1
                continue
            if not MEANINGFUL_RE.search(line) and not line.startswith(("|", "#")):
                stats.removed_noise_lines += 1
                continue

            is_structure = line.startswith("#") or line.startswith("|")
            is_long = len(line) >= 40 and not is_structure
            if is_long:
                canonical = line.lower()
                if canonical in seen_lines:
                    stats.removed_duplicate_lines += 1
                    continue
                fingerprint = _simhash64(line)
                if any(
                    _hamming(fingerprint, previous) <= 3 for previous in recent_simhashes[-200:]
                ):
                    stats.removed_duplicate_lines += 1
                    continue
                seen_lines.add(canonical)
                recent_simhashes.append(fingerprint)

            kept.append(line)

        while kept and kept[0] == "":
            kept.pop(0)
        while kept and kept[-1] == "":
            kept.pop()
        kept_pages.append("\n".join(kept))

    cleaned = BLANK_LINES_RE.sub("\n\n", "\f".join(kept_pages)).strip()
    stats.cleaned_chars = len(cleaned)
    return CleanedDocument(text=cleaned, stats=stats)
