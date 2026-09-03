"""Keep internal case UIDs out of user-facing payloads.

The rule is narrower than it looks: the thing worth hiding is the *case* UID, a
database identifier that means nothing to a lawyer and that the UI never needs
in prose. Other UUIDs are not the same thing.

`paragraph_uid` and `chunk_uid` in particular are load-bearing. They are how a
citation on an insight card finds the paragraph it came from -- the frontend
renders each paragraph with `data-para-id={paragraph_uid}`, so redacting the
value breaks the click-through from an AI claim to its supporting passage
(architecture doc rule 16). Masking every UUID in the structure silently did
exactly that.
"""
import re
from typing import Any

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)

#: Keys whose UUID values are deliberately part of the response contract. They
#: identify a passage, never a case, so there is nothing to leak.
ID_KEYS = frozenset(
    {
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


def remove_case_uid_recursive(obj: Any) -> Any:
    """Deep-copy a structure with `case_uid` keys dropped and UIDs masked in text.

    Values under a key in :data:`ID_KEYS` pass through untouched: they are
    identifiers the client was given on purpose.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "case_uid":
                continue
            out[k] = v if k in ID_KEYS else remove_case_uid_recursive(v)
        return out
    if isinstance(obj, list):
        return [remove_case_uid_recursive(i) for i in obj]
    if isinstance(obj, str):
        return mask_case_uid_in_text(obj)
    return obj
