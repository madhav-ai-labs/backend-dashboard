from __future__ import annotations

import re
from typing import Any

DATE_RE = re.compile(r"\b(\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b")


def extract_timeline_candidates(text: str, limit: int = 50) -> list[dict[str, Any]]:
    out = []
    for m in DATE_RE.finditer(text or ""):
        start = max(0, m.start() - 120)
        end = min(len(text), m.end() + 180)
        out.append({"date_text": m.group(1), "context": re.sub(r"\s+", " ", text[start:end]).strip()})
        if len(out) >= limit:
            break
    return out


def extract_issue_candidates(text: str, limit: int = 25) -> list[str]:
    candidates = []
    for line in (text or "").splitlines():
        clean = line.strip()
        if not clean:
            continue
        lower = clean.lower()
        if "whether" in lower or "issue" in lower or "question" in lower:
            candidates.append(clean[:500])
        if len(candidates) >= limit:
            break
    return candidates
