from __future__ import annotations

import re
from typing import List, Dict


def chunk_text(text: str, *, max_words: int = 450, overlap: int = 60) -> list[dict]:
    words = re.findall(r"\S+", text or "")
    chunks = []
    if not words:
        return chunks
    i = 0
    idx = 0
    while i < len(words):
        part = words[i:i + max_words]
        chunks.append({
            "chunk_index": idx,
            "chunk_text": " ".join(part),
            "word_count": len(part),
            "token_count": max(1, int(len(part) * 1.3)),
            "chunk_type": "workspace_document",
        })
        idx += 1
        if i + max_words >= len(words):
            break
        i += max_words - overlap
    return chunks
