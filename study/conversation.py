"""A study conversation: the turn before, and the conversation read back.

    earlier(session_uid)  -> what the previous turn asked and answered
    turns(session_uid)    -> every kept turn, for reopening from History

A study question can follow another: "explain that more simply", "give me an
example", "is that still the position?". Such a question means nothing by
itself, so the turn before it is carried into the prompt, as material to read
and never as instruction. A question that starts a new topic carries nothing
(`intent.continues` decides which this is): an assumption made for one
question must not quietly govern the next.

Conversations are ordinary sessions (`sessions/service.py`), of type `study`,
outside any matter. That service authorizes every read and write; this module
never reads a session table itself, and the static scan in
`authz_leakage_check.py` fails if it tries.
"""
from __future__ import annotations

from typing import Any

from Backend.study import blocks as study_blocks, presentations, provenance

#: How much of the earlier answer is carried into a follow-up's prompt.
MAX_CARRIED = 2400


class NotAStudySession(LookupError):
    """The session does not exist, is not the caller's, or is not a study conversation."""


def _session(session_uid: str, verb: str = "view") -> dict[str, Any]:
    from Backend.authz.guard import AccessDenied
    from Backend.sessions.service import get_session

    try:
        session = get_session(str(session_uid), verb)
    except AccessDenied:
        session = None
    if not session or session.get("session_type") != "study" or session.get("matter_id") is not None:
        raise NotAStudySession(str(session_uid))
    return session


def _pairs(session_uid: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    from Backend.sessions.service import get_messages

    messages = get_messages(session_uid, limit=200)
    out, question = [], None
    for message in messages:
        if message.get("role") == "user":
            question = message
        elif message.get("role") == "assistant" and question is not None:
            out.append((question, message))
            question = None
    return out


def earlier(session_uid: str) -> dict[str, Any]:
    """The last kept turn of a conversation, for a follow-up to build on."""
    _session(session_uid, "edit")
    pairs = _pairs(session_uid)
    if not pairs:
        raise NotAStudySession(str(session_uid))
    question, answer = pairs[-1]
    kept = (answer.get("metadata") or {}).get("study") or {}
    return {
        "session_uid": str(session_uid), "turn": len(pairs),
        "question": question.get("content") or "", "answer": (answer.get("content") or "")[:MAX_CARRIED],
        "presentation": kept.get("presentation"), "subject": kept.get("subject") or question.get("content") or "",
        "case_uid": kept.get("case_uid"), "template": (question.get("metadata") or {}).get("template"),
    }


def view(question: dict[str, Any], answer: dict[str, Any], turn: int) -> dict[str, Any]:
    """One kept turn as a screen needs it. An answer kept before answers had
    blocks is given them now, from its text: nothing is generated to do it."""
    meta = answer.get("metadata") or {}
    kept = meta.get("study") or {}
    evidence = answer.get("evidence") or []
    made = kept.get("blocks")
    if not made:
        parsed = study_blocks.parse(answer.get("content") or "", presentations.get(kept.get("presentation") or "concept"))
        made = provenance.apply(parsed["blocks"], evidence)["blocks"]
    return {
        "turn": turn, "question": question.get("content") or "", "template": (question.get("metadata") or {}).get("template"),
        "asked_at": question.get("created_at"), "answered_at": answer.get("created_at"),
        "status": "ok", "answer": answer.get("content") or "",
        "verification_status": meta.get("verification_status"), "verification": meta.get("verification") or {},
        "evidence": evidence, "blocks": made,
        **{k: kept.get(k) for k in ("presentation", "intent", "provenance", "coverage", "assumptions", "limits",
                                    "actions", "formats", "removed", "grounding", "follow_up") if kept.get(k) is not None},
    }


def turns(session_uid: str) -> dict[str, Any]:
    """A kept conversation, oldest turn first."""
    from Backend.auth.context import get_current_context
    from Backend.study import feedback

    session = _session(session_uid)
    pairs = _pairs(session_uid)
    said = feedback.for_turns(int(session["id"]), int(get_current_context()["user_id"]))
    # `session_id` is for this package's own use (feedback); the route does not send it.
    return {"session_uid": session["session_uid"], "session_id": int(session["id"]), "title": session.get("title"),
            "created_at": session.get("created_at"), "updated_at": session.get("updated_at"),
            "turns": [{**view(q, a, n), "feedback": said.get(n, [])} for n, (q, a) in enumerate(pairs, 1)]}
