from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql
from Backend.utils.text import short_snippet


def exact_phrase_search(phrase: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    """Paragraphs containing the phrase, word for word.

    The substring test is what makes it exact, and on its own it reads every
    paragraph in the corpus. So the stored, indexed `search_vector` finds the
    paragraphs that hold the phrase's words in sequence first, and the
    substring test then runs on those alone. A phrase made only of stop words
    has no indexed form, and falls back to the substring test by itself.

    One consequence: a phrase now ends on a whole word. `"bail app"` used to
    match "bail application" by accident of being a substring, and no longer does.
    """
    fsql, fparams = build_case_filter_sql(filters, "c")
    indexed = int((fetch_one("SELECT numnode(phraseto_tsquery('english', immutable_unaccent(%s))) AS n",
                             [phrase]) or {}).get("n") or 0) > 0
    words_in_sequence = "p.search_vector @@ phraseto_tsquery('english', immutable_unaccent(%s)) AND " if indexed else ""
    # With the index the matches are few, so the best of them can be chosen.
    # Without it every paragraph is read, and choosing the best would mean
    # reading all of them before returning any: the first `limit` found are
    # taken instead, as this always did.
    best_first = "ORDER BY score DESC, c.judgment_year DESC NULLS LAST, p.id" if indexed else ""
    rows = fetch_all(
        f"""
        WITH paragraph_hits AS (
            SELECT
                c.id AS case_id,
                c.case_uid,
                c.case_title,
                c.court_name,
                c.judgment_year,
                c.primary_citation,
                c.neutral_citation,
                c.petitioner,
                c.respondent,
                p.id AS paragraph_id,
                p.paragraph_number,
                p.page_number,
                left(p.para_text, 4000) AS para_text,
                (0.85 + COALESCE(p.importance_score,0) * 0.10)::float AS score,
                'exact_phrase_paragraph' AS match_type
            FROM legal_paragraphs p
            JOIN legal_cases c ON c.id = p.case_id
            WHERE {words_in_sequence}COALESCE(p.clean_text, p.para_text, '') ILIKE %s
            {fsql}
            {best_first}
            LIMIT %s OFFSET %s
        )
        SELECT * FROM paragraph_hits
        ORDER BY score DESC, judgment_year DESC NULLS LAST, paragraph_id
        """,
        [*([phrase] if indexed else []), f"%{phrase}%", *fparams, limit, offset],
    )
    out = []
    for r in rows_to_jsonable(rows):
        r["snippet"] = short_snippet(r.get("para_text"))
        out.append(r)
    return out
