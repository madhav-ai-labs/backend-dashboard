import re
from typing import Any

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)


def mask_case_uid_in_text(text: str) -> str:
    if not text:
        return text
    return UUID_RE.sub("[REDACTED_CASE_UID]", text)


def _remove_case_uid_from_dict(d: dict) -> dict:
    if not isinstance(d, dict):
        return d
    out = {}
    for k, v in d.items():
        if k == "case_uid":
            continue
        # shallow: keep other values as-is
        out[k] = v
    return out


def remove_case_uid_recursive(obj: Any) -> Any:
    """Recursively remove `case_uid` keys from dicts or lists.

    Returns a deep-copied structure with `case_uid` keys stripped.
    """
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "case_uid":
                continue
            out[k] = remove_case_uid_recursive(v)
        return out
    if isinstance(obj, list):
        return [remove_case_uid_recursive(i) for i in obj]
    if isinstance(obj, str):
        return mask_case_uid_in_text(obj)
    return obj
