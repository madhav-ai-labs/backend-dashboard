"""What a research analysis — or a healing check — was derived from.

Phase 2 keeps derived knowledge around indefinitely, which is only safe if every
stored result can say which version of the judgment it read. Dates are not
enough: a re-ingestion can rewrite a judgment's text without anyone touching the
analysis rows, and "generated last Tuesday" says nothing about whether last
Tuesday's text is still the text.

So a version is two hashes:

  source_content_hash  the judgment text the analysis rests on — the case's
                       semantic chunks, or its paragraphs for the 24,874 cases
                       that were never chunked. Ordered, and each unit hashed
                       with its own uid, so a reordering is a change too.

  metadata_hash        the RAW healable metadata fields as ingestion stored them.
                       Raw on purpose: approving a correction changes the
                       resolved view (`v_resolved_cases`), not `legal_cases`, so
                       it cannot make a case look new and trigger a second
                       healing run on its own correction.

`case_source_versions` records each distinct pair once, with a human-readable
`version_no`. Rows are only ever inserted.

Cost: one aggregate query per table, measured at ~100 ms on the largest case in
the corpus (1,781 chunks) and a few milliseconds on a typical one.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

import psycopg2

from Backend.db import execute, fetch_all, fetch_one

#: The metadata fields self-healing verifies. Declared here, not in `healing/`,
#: because the version hash has to cover exactly these and the research layer
#: must not import the healing engine.
HEALABLE_FIELDS: tuple[str, ...] = (
    "case_title",
    "petitioner",
    "respondent",
    "court_name",
    "judgment_date",
    "case_number",
)

#: What `source_content_hash` is when a case has neither chunks nor paragraphs.
#: A real value rather than NULL so two empty versions compare equal.
EMPTY_SOURCE = "empty"

# chr() rather than literal punctuation keeps these free of `%`, which psycopg2
# would read as a placeholder.
_CHUNK_HASH_SQL = """
    SELECT md5(string_agg(chunk_uid || chr(58) || md5(coalesce(chunk_text, '')),
                          chr(124) ORDER BY chunk_index, chunk_uid)) AS h,
           count(*) AS n
    FROM legal_semantic_chunks
    WHERE case_uid = %s
"""

_PARAGRAPH_HASH_SQL = """
    SELECT md5(string_agg(paragraph_uid || chr(58) || md5(coalesce(para_text, '')),
                          chr(124) ORDER BY paragraph_number NULLS LAST, paragraph_uid)) AS h,
           count(*) AS n
    FROM legal_paragraphs
    WHERE case_uid = %s
"""


def content_hash(case_uid: str) -> tuple[str, str]:
    """(hash, basis) for the judgment text. Basis is chunks | paragraphs | none."""
    row = fetch_one(_CHUNK_HASH_SQL, [case_uid]) or {}
    if row.get("n"):
        return str(row["h"]), "chunks"
    row = fetch_one(_PARAGRAPH_HASH_SQL, [case_uid]) or {}
    if row.get("n"):
        return str(row["h"]), "paragraphs"
    return EMPTY_SOURCE, "none"


def metadata_hash(raw: dict[str, Any]) -> str:
    """Hash of the raw healable fields. Dates are stringified, NULL stays null."""
    payload = {f: (None if raw.get(f) is None else str(raw.get(f))) for f in HEALABLE_FIELDS}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()[:32]


def load_raw_case(case_uid: str) -> dict[str, Any] | None:
    """The case row exactly as ingestion stored it — never the resolved view."""
    columns = ", ".join(HEALABLE_FIELDS)
    return fetch_one(
        f"SELECT id AS case_id, case_uid, {columns}, judgment_year FROM legal_cases WHERE case_uid = %s",
        [case_uid],
    )


def current_source_version(case_uid: str) -> dict[str, Any] | None:
    """The version this case is at right now, recording it if it is new.

    None when the case does not exist. Safe under concurrency: two requests that
    compute the same new version race on the unique key, and the loser reads the
    winner's row.
    """
    raw = load_raw_case(case_uid)
    if not raw:
        return None
    c_hash, basis = content_hash(case_uid)
    m_hash = metadata_hash(raw)

    for _ in range(3):
        existing = fetch_one(
            """
            SELECT id, version_no, source_content_hash, metadata_hash, created_at
            FROM case_source_versions
            WHERE case_uid = %s AND source_content_hash = %s AND metadata_hash = %s
            """,
            [case_uid, c_hash, m_hash],
        )
        if existing:
            return {**existing, "case_uid": case_uid, "case_id": raw["case_id"], "basis": basis}
        try:
            created = execute(
                """
                INSERT INTO case_source_versions (case_uid, version_no, source_content_hash, metadata_hash)
                SELECT %s, COALESCE(MAX(version_no), 0) + 1, %s, %s
                FROM case_source_versions WHERE case_uid = %s
                RETURNING id, version_no, source_content_hash, metadata_hash, created_at
                """,
                [case_uid, c_hash, m_hash, case_uid],
            )
        except psycopg2.errors.UniqueViolation:
            # Another request recorded this version (or took this version_no)
            # between our read and our insert. Read again.
            continue
        if created:
            return {**created[0], "case_uid": case_uid, "case_id": raw["case_id"], "basis": basis}
    raise RuntimeError(f"Could not record a source version for {case_uid}")


def version_numbers(ids: list[int]) -> dict[int, int]:
    """source_version_id -> version_no, for labelling stored analyses."""
    ids = sorted({i for i in ids if i})
    if not ids:
        return {}
    rows = fetch_all("SELECT id, version_no FROM case_source_versions WHERE id = ANY(%s)", [ids])
    return {int(r["id"]): int(r["version_no"]) for r in rows}
