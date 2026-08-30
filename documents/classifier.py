from __future__ import annotations

import re

# Ordered most-specific first. Each entry is a document type and the patterns
# that identify it.
#
# Patterns are matched on WORD BOUNDARIES. The previous implementation used bare
# substring tests, and `"fir" in value` matches "first", "firm", "confirm" and
# "affirmed" -- words that appear in nearly every judgment -- so almost any
# upload was filed as an FIR regardless of what it actually was.
_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("fir", (r"first information report", r"\bf\.?i\.?r\.?\b")),
    ("charge_sheet", (r"\bcharge[\s-]?sheet\b", r"\bchargesheet\b")),
    ("affidavit", (r"\baffidavit\b",)),
    ("contract", (r"\bagreement\b", r"\bcontract\b", r"\bmemorandum of understanding\b")),
    ("petition", (r"\bpetition\b", r"\bwrit\b", r"\bapplication\b")),
    ("court_order", (r"\border\b", r"\bjudgment\b", r"\bjudgement\b", r"\bdecree\b")),
    ("notice", (r"\bnotice\b",)),
]


def _match(value: str) -> str | None:
    for doc_type, patterns in _RULES:
        if any(re.search(p, value) for p in patterns):
            return doc_type
    return None


def classify_document(filename: str, text: str) -> str:
    """
    Best-effort document type.

    The filename is consulted on its own first: people name legal documents for
    what they are ("Order dated 14-03-1978.pdf"), whereas the body of a judgment
    mentions every document type in passing, so body text alone misclassifies.
    """
    by_name = _match((filename or "").lower())
    if by_name:
        return by_name
    return _match((text or "")[:2000].lower()) or "document"
