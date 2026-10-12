from __future__ import annotations

import re

#: The marker `extract_worker.py` writes above each page: `[Page 3]`, or
#: `[Page 3 · OCR]` for a page whose text was read from its picture.
_PAGE = re.compile(r"(?m)^\[Page (\d+)( · OCR)?\][ \t]*$")


def split_pages(text: str) -> list[tuple[int, str]]:
    """(page number, that page's text) for text carrying page markers, in order.
    Empty when it carries none."""
    marks = list(_PAGE.finditer(text or ""))
    pages = []
    for i, mark in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        pages.append((int(mark.group(1)), text[mark.end():end].strip()))
    return pages


def page_stats(text: str) -> tuple[int, list[int]]:
    """(how many pages, which of them have no text). A page with no text is what
    a scanned page looks like to a text extractor."""
    pages = split_pages(text)
    return len(pages), [number for number, body in pages if not body]


def ocr_pages(text: str) -> list[int]:
    """The pages whose text was read from a picture rather than found in the file."""
    return [int(m.group(1)) for m in _PAGE.finditer(text or "") if m.group(2)]


def _windows(words: list[str], max_words: int, overlap: int) -> list[list[str]]:
    out = []
    i = 0
    while i < len(words):
        out.append(words[i:i + max_words])
        if i + max_words >= len(words):
            break
        i += max_words - overlap
    return out


def chunk_text(text: str, *, max_words: int = 450, overlap: int = 60, paged: bool = False) -> list[dict]:
    """Cut a document's text into passages.

    With `paged` (a PDF), a passage never crosses a page, and carries the page
    it is on: that number is what lets a fact read from the passage say "page
    3", and a lawyer open the document there. Without it the text is one run.
    """
    pages = split_pages(text) if paged else []
    runs: list[tuple[int | None, str]] = pages if pages else [(None, text or "")]
    chunks = []
    for page, body in runs:
        if pages:
            body = _PAGE.sub("", body)
        for part in _windows(re.findall(r"\S+", body), max_words, overlap):
            chunks.append({
                "chunk_index": len(chunks),
                "page_number": page,
                "chunk_text": " ".join(part),
                "word_count": len(part),
                "token_count": max(1, int(len(part) * 1.3)),
                "chunk_type": "workspace_document",
            })
    return chunks
