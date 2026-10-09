"""Keep internal identifiers out of the *prose* a user reads.

A UUID has no business in a sentence: a query echoed back, a generated answer
or a paragraph of evidence text. Those are masked wherever they appear.

A UUID held under a key that names it is a different thing. `paragraph_uid` and
`chunk_uid` are how a citation on an insight card finds the paragraph it came
from -- the frontend renders each paragraph with `data-para-id={paragraph_uid}`,
so redacting the value breaks the click-through from an AI claim to its
supporting passage (architecture doc rule 16). Masking every UUID in the
structure silently did exactly that.

`case_uid` is the same kind of thing and is now treated the same way. It used to
be dropped from evidence, on the reasoning that it means nothing to a lawyer.
But it is what a search result already carries and what `/research/<case_uid>`
routes on, and without it a source an answer cites cannot be opened: the reader
is shown a claim and a case title and given no way to go and read the case.
"""
import re
from typing import Any

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)

#: Keys whose UUID values are deliberately part of the response contract: each
#: is the handle a client needs to open the thing it names.
ID_KEYS = frozenset(
    {
        "case_uid",
        "paragraph_id",
        "paragraph_uid",
        "chunk_uid",
        "chunk_id",
        "event_uid",
        "matter_uid",
        "artifact_uid",
        "document_uid",
        "session_uid",
    }
)


def mask_case_uid_in_text(text: str) -> str:
    """Redact any case UID appearing in free text.

    Applied to prose -- queries, generated answers, paragraph text -- where a
    UUID has no business appearing at all, so blanket masking is safe there.
    """
    if not text:
        return text
    return UUID_RE.sub("[REDACTED_CASE_UID]", text)


def mask_case_uids(obj: Any) -> Any:
    """Deep-copy a structure with UUIDs masked wherever they sit in text.

    Values under a key in :data:`ID_KEYS` pass through untouched: they are
    identifiers the client was given on purpose.
    """
    if isinstance(obj, dict):
        return {k: v if k in ID_KEYS else mask_case_uids(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [mask_case_uids(i) for i in obj]
    if isinstance(obj, str):
        return mask_case_uid_in_text(obj)
    return obj
