"""Where notifications come from.

One module rather than `notify()` calls scattered through nine services: the
wording of what the bell says is a product decision, and keeping it in one file
means you can read the whole vocabulary at once instead of grepping for it.

Every function here is best-effort. `notify()` already swallows its own
failures, and these add nothing that can raise, so a producer can be called on
the success path of a write without any risk to it.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from Backend.notifications.service import notify

# Which calendar event types are worth interrupting someone for. A "focus"
# block the user just made for themselves is not news; a hearing is.
_EVENT_NOTIFY_TYPE = {
    "hearing": "hearing",
    "deadline": "deadline",
    "filing": "deadline",
    "court-order": "case-update",
    "court_order": "case-update",
    "deposition": "hearing",
}


def event_created(event: Optional[Dict[str, Any]]) -> None:
    if not event:
        return
    kind = _EVENT_NOTIFY_TYPE.get(str(event.get("event_type") or "").lower())
    if not kind:
        return
    matter = event.get("matter_title")
    when = str(event.get("starts_at") or "")[:10]
    notify(
        kind,
        str(event.get("title") or "Untitled entry"),
        body=("Listed for " + when if when else "") + (" on " + str(matter) if matter else ""),
        href="/workspace/calendar",
        entity_type="workspace_event",
        entity_uid=str(event.get("event_uid") or ""),
    )


def document_uploaded(document: Optional[Dict[str, Any]]) -> None:
    if not document:
        return
    name = document.get("file_name") or document.get("title") or "A document"
    doc_type = str(document.get("document_type") or "").replace("_", " ").strip()
    notify(
        "document",
        "Upload processed",
        body=str(name) + (" was classified as " + doc_type + "." if doc_type else " was added."),
        href="/workspace/cases",
        entity_type="workspace_document",
        entity_uid=str(document.get("document_uid") or ""),
    )


def matter_created(matter: Optional[Dict[str, Any]]) -> None:
    if not matter:
        return
    notify(
        "case-update",
        "Case added",
        body=str(matter.get("title") or "A new matter") + " is now in your workspace.",
        href="/workspace/cases/" + str(matter.get("matter_uid") or ""),
        entity_type="workspace_matter",
        entity_uid=str(matter.get("matter_uid") or ""),
    )


def artifact_created(artifact: Optional[Dict[str, Any]]) -> None:
    if not artifact:
        return
    notify(
        "system",
        "Draft ready for review",
        body=str(artifact.get("title") or "Your draft") + " finished generating.",
        href="/drafting?artifact=" + str(artifact.get("artifact_uid") or ""),
        entity_type="workspace_artifact",
        entity_uid=str(artifact.get("artifact_uid") or ""),
    )
