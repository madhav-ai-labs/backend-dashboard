"""What a reader said about a study answer.

    give(session_uid, turn, category, note) -> the feedback, recorded
    available()                             -> is the table there

Feedback is optional and small: a category from a fixed list and, if the
person wants, a sentence. It is about one answer, named by its conversation and
its place in it. The question and the answer are not copied here; they are in
the session, and feedback goes when the session does.

The categories map onto what could actually be wrong, so that a pile of
feedback can be read: a claim that is false or out of date, a source that does
not say what the answer says it does, a missing source, the wrong form of
answer, the wrong depth, or simply unclear.
"""
from __future__ import annotations

from typing import Any

from Backend.db import execute, table_exists

CATEGORIES: tuple[str, ...] = ("helpful", "not_helpful", "unclear", "missing_source", "incorrect_or_outdated",
                               "wrong_format", "too_basic", "too_detailed", "source_does_not_support")
#: What each category is a signal about, for whoever reads the feedback.
CONCERNS: dict[str, str] = {
    "helpful": "none", "not_helpful": "unspecified", "unclear": "clarity", "missing_source": "source_quality",
    "incorrect_or_outdated": "factual_accuracy", "wrong_format": "presentation_choice", "too_basic": "depth",
    "too_detailed": "depth", "source_does_not_support": "citation_mismatch",
}
MAX_NOTE = 1000


class FeedbackError(Exception):
    def __init__(self, message: str, status: int = 422) -> None:
        super().__init__(message)
        self.status = status


def available() -> bool:
    return table_exists("study_feedback")


def give(session_uid: str, turn: int, category: str, note: str | None = None) -> dict[str, Any]:
    from Backend.auth.context import get_current_context
    from Backend.study import conversation

    if category not in CATEGORIES:
        raise FeedbackError("That is not a kind of feedback Study Mode records.")
    if not available():
        raise FeedbackError("Feedback is not set up on this deployment yet.", 503)
    try:
        kept = conversation.turns(session_uid)
    except conversation.NotAStudySession:
        raise FeedbackError("That study conversation could not be found.", 404) from None
    answer = next((t for t in kept["turns"] if t["turn"] == int(turn)), None)
    if answer is None:
        raise FeedbackError("That answer is not in this conversation.", 404)
    ctx = get_current_context()
    text = " ".join(str(note or "").split())[:MAX_NOTE] or None
    rows = execute(
        "INSERT INTO study_feedback (organization_id, user_id, session_id, turn, category, presentation, grounding, note) "
        "SELECT %s, %s, s.id, %s, %s, %s, %s, %s FROM (SELECT %s::bigint AS id) s "
        "ON CONFLICT (session_id, turn, user_id, category) DO UPDATE SET note = EXCLUDED.note, created_at = NOW() "
        "RETURNING feedback_uid::text AS feedback_uid, created_at",
        [ctx["organization_id"], ctx["user_id"], int(turn), category, answer.get("presentation"), answer.get("grounding"),
         text, kept["session_id"]], returning=True)
    return {"feedback_uid": rows[0]["feedback_uid"], "session_uid": kept["session_uid"], "turn": int(turn),
            "category": category, "concern": CONCERNS[category], "recorded": True}


def for_turns(session_id: int, user_id: int) -> dict[int, list[str]]:
    """What this person has already said about each answer of a conversation."""
    from Backend.db import fetch_all

    if not available():
        return {}
    out: dict[int, list[str]] = {}
    for row in fetch_all("SELECT turn, category FROM study_feedback WHERE session_id = %s AND user_id = %s "
                         "ORDER BY created_at", [session_id, user_id]):
        out.setdefault(int(row["turn"]), []).append(row["category"])
    return out
