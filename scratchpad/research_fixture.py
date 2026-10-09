"""Seed and remove Phase 2 fixtures for the browser suites.

The frontend suites (`Frontend/scratchpad/research-archive-check.mjs`,
`review-check.mjs`) drive the real backend. What they need in the database —
archived analyses at chosen versions and staleness, correction proposals with
evidence — cannot be produced through the API without a real model run, so this
writes it directly, marked so it can be removed exactly.

Every row it writes is tagged `fixture = research_fixture` (or created for a case
it verified was untouched), and `cleanup` removes precisely those.

    python Backend/scratchpad/research_fixture.py archive      # prints JSON
    python Backend/scratchpad/research_fixture.py review       # prints JSON
    python Backend/scratchpad/research_fixture.py resolved <case_uid> <field>
    python Backend/scratchpad/research_fixture.py fingerprint <case_uid>
    python Backend/scratchpad/research_fixture.py cleanup <case_uid>

Progressive Loader (research-loader-check.mjs) — jobs are driven by hand, so a
browser suite can watch every state without a model or a worker:

    python Backend/scratchpad/research_fixture.py archive-full          # 9 current presets
    python Backend/scratchpad/research_fixture.py loader-jobs <case_uid>
    python Backend/scratchpad/research_fixture.py loader-run <case_uid> <preset> <stage>
    python Backend/scratchpad/research_fixture.py loader-complete <case_uid> <preset>
    python Backend/scratchpad/research_fixture.py loader-fail <case_uid> <preset>
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ["HEALING_WORKER_ENABLED"] = "false"

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one, init_pool  # noqa: E402

TAG = "research_fixture"


def pick_case() -> dict:
    """A chunked case with paragraphs that no Phase 2 table has touched."""
    return fetch_one(
        """
        SELECT c.case_uid, c.id FROM legal_cases c
        WHERE c.case_title IS NOT NULL AND c.petitioner IS NOT NULL
          AND EXISTS (SELECT 1 FROM legal_semantic_chunks s WHERE s.case_uid = c.case_uid)
          AND (SELECT count(*) FROM legal_paragraphs p WHERE p.case_uid = c.case_uid) >= 3
          AND NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = c.case_uid)
          AND NOT EXISTS (SELECT 1 FROM metadata_correction_candidates m WHERE m.case_uid = c.case_uid)
          AND NOT EXISTS (SELECT 1 FROM model_jobs j WHERE j.case_uid = c.case_uid)
        ORDER BY c.id DESC LIMIT 1
        """
    )


def cleanup(case_uid: str) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        # The loader's jobs for this case (prefetch and clicks), with their
        # requests and workflows, and what opening it recorded.
        cur.execute("SELECT id, request_id, workflow_id FROM orch_jobs WHERE case_uid = %s", [case_uid])
        jobs = [dict(r) for r in cur.fetchall()]
        ids = [j["id"] for j in jobs]
        # Outbox before jobs: the relay locks an outbox row and then its job.
        cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [ids])
        cur.execute("DELETE FROM orch_queue_items WHERE job_id = ANY(%s)", [ids])
        cur.execute("DELETE FROM ai_provenance WHERE job_id = ANY(%s)", [ids])
        cur.execute("UPDATE orch_requests SET workflow_id = NULL WHERE id = ANY(%s)", [[j["request_id"] for j in jobs]])
        cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [ids])
        cur.execute("DELETE FROM orch_workflows WHERE id = ANY(%s)", [[j["workflow_id"] for j in jobs]])
        cur.execute("DELETE FROM orch_requests WHERE id = ANY(%s)", [[j["request_id"] for j in jobs]])
        cur.execute("DELETE FROM research_load_events WHERE case_uid = %s", [case_uid])
        cur.execute("DELETE FROM metadata_application_log WHERE case_uid = %s", [case_uid])
        cur.execute("DELETE FROM metadata_correction_candidates WHERE case_uid = %s", [case_uid])
        cur.execute("UPDATE research_analyses SET superseded_by = NULL WHERE case_uid = %s", [case_uid])
        cur.execute("DELETE FROM research_analyses WHERE case_uid = %s", [case_uid])
        cur.execute("DELETE FROM model_jobs WHERE case_uid = %s", [case_uid])
        cur.execute("DELETE FROM case_source_versions WHERE case_uid = %s", [case_uid])


def _analysis(cur, case: dict, source: dict, preset: str, version: int, status: str, answer: str,
              evidence: list, *, generated_ago: str = "1 hour") -> int:
    cur.execute(
        f"""
        INSERT INTO research_analyses (case_id, case_uid, preset, analysis_version, status, source_version_id,
            source_content_hash, preset_version, model_version, answer, evidence, verification, generated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, 'fixture-preset', 'ollama:fixture-model', %s, %s, %s,
                NOW() - INTERVAL '{generated_ago}')
        RETURNING id
        """,
        [case["id"], case["case_uid"], preset, version, status, source["id"],
         source["source_content_hash"], answer, as_jsonb(evidence),
         as_jsonb({"verification_status": "verified"})],
    )
    return cur.fetchone()["id"]


def seed_archive() -> dict:
    from Backend.research.source_version import current_source_version

    case = pick_case()
    # An earlier version of the judgment's text, recorded first, so the critically
    # stale analysis points at a genuinely older source version (v1) and the case
    # is now at v2 — the way a re-ingestion would actually look.
    from Backend.research.source_version import load_raw_case, metadata_hash

    earlier = execute(
        """
        INSERT INTO case_source_versions (case_uid, version_no, source_content_hash, metadata_hash)
        VALUES (%s, 1, 'an-earlier-judgment-text', %s) RETURNING id, version_no, source_content_hash
        """,
        [case["case_uid"], metadata_hash(load_raw_case(case["case_uid"]))],
    )[0]
    source = current_source_version(case["case_uid"])
    paras = fetch_all(
        "SELECT paragraph_uid, paragraph_number FROM legal_paragraphs WHERE case_uid = %s "
        "ORDER BY paragraph_number NULLS LAST LIMIT 2",
        [case["case_uid"]],
    )
    evidence = [
        {"evidence_id": f"E{i + 1}", "paragraph_id": p["paragraph_uid"], "paragraph_number": p["paragraph_number"],
         "text": "fixture evidence"}
        for i, p in enumerate(paras)
    ]
    with db_cursor(commit=True) as cur:
        v1 = _analysis(cur, case, source, "key-points", 1, "historical",
                       "- FIXTURE v1: the earlier reading of the holding [E1].", evidence, generated_ago="2 days")
        v2 = _analysis(cur, case, source, "key-points", 2, "current",
                       "- FIXTURE v2: the court allowed the appeal [E1].\n- FIXTURE v2: costs were not awarded [E2].",
                       evidence)
        cur.execute("UPDATE research_analyses SET superseded_by = %s WHERE id = %s", [v2, v1])
        _analysis(cur, case, source, "legal-test", 1, "current",
                  "- FIXTURE legal test: the court applied the Wednesbury standard [E1].", evidence)
        _analysis(cur, case, earlier, "arguments", 1, "current",
                  "- FIXTURE arguments: the petitioner argued delay [E1].", evidence)
        _analysis(cur, case, source, "strategy", 1, "current",
                  "- FIXTURE strategy: the delay argument succeeded [E2].", evidence, generated_ago="3 days")
        # A non-identity correction applied two days ago: stale for anything
        # generated before it (strategy), current for everything after.
        cur.execute(
            """
            INSERT INTO metadata_correction_candidates (correction_uid, case_id, case_uid, field_name,
                current_value, suggested_value, confidence, source, reason, status, applied_at, raw_data)
            VALUES (gen_random_uuid(), %s, %s, 'case_type', 'Civil', 'Civil Appeal', 0.9, 'fixture', 'fixture',
                    'approved', NOW() - INTERVAL '2 days', %s)
            """,
            [case["id"], case["case_uid"], as_jsonb({"fixture": TAG, "correction_class": "substantive"})],
        )
        # And one open proposal, so the verification chip has something to say.
        cur.execute(
            """
            INSERT INTO metadata_correction_candidates (correction_uid, case_id, case_uid, field_name,
                current_value, suggested_value, confidence, source, reason, status, evidence, raw_data)
            VALUES (gen_random_uuid(), %s, %s, 'petitioner', 'x', 'Fixture Petitioner', 0.8, 'self_healing',
                    'fixture', 'pending', %s, %s)
            """,
            [case["id"], case["case_uid"],
             as_jsonb({"passage": {"ref": "E1", "text": "Fixture Petitioner ... Appellant"}, "quote": "Fixture Petitioner"}),
             as_jsonb({"fixture": TAG, "correction_class": "substantive"})],
        )
    return {"case_uid": case["case_uid"], "source_version": source["version_no"],
            "first_paragraph_uid": paras[0]["paragraph_uid"] if paras else None}


def seed_archive_full() -> dict:
    """A case with all nine presets current: opening it has nothing to prepare."""
    from Backend.research.presets import PRESET_IDS
    from Backend.research.source_version import current_source_version

    case = pick_case()
    source = current_source_version(case["case_uid"])
    with db_cursor(commit=True) as cur:
        for preset in PRESET_IDS:
            _analysis(cur, case, source, preset, 1, "current", f"- FIXTURE full {preset}: the court allowed the appeal.", [])
    return {"case_uid": case["case_uid"]}


_ACTIVE = "('created', 'queued', 'running', 'committing', 'retrying')"


def _active_job(case_uid: str, preset: str) -> dict | None:
    return fetch_one(
        f"SELECT id, workflow_id FROM orch_jobs WHERE case_uid = %s AND operation = 'research.generate' "
        f"AND payload->>'preset' = %s AND status IN {_ACTIVE} ORDER BY id DESC LIMIT 1",
        [case_uid, preset],
    )


def loader_jobs(case_uid: str) -> list[dict]:
    rows = fetch_all(
        "SELECT payload->>'preset' AS preset, status, gate_priority, gate_rank, user_id, job_uid::text AS job_uid, "
        "payload->>'origin' AS origin FROM orch_jobs WHERE case_uid = %s AND operation = 'research.generate' ORDER BY id",
        [case_uid],
    )
    return [dict(r) for r in rows]


def loader_run(case_uid: str, preset: str, stage: str) -> dict:
    job = _active_job(case_uid, preset)
    if not job:
        return {"error": "no active job"}
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE orch_jobs SET status = 'running', started_at = NOW(), attempts = attempts + 1, "
                    "locked_by = 'research-fixture', locked_until = NOW() + INTERVAL '10 minutes', updated_at = NOW() "
                    "WHERE id = %s", [job["id"]])
        cur.execute("DELETE FROM orch_queue_items WHERE job_id = %s", [job["id"]])
        cur.execute("SELECT COALESCE(max(seq), 0) + 1 AS seq FROM orch_job_events WHERE job_id = %s", [job["id"]])
        seq = cur.fetchone()["seq"]
        cur.execute("INSERT INTO orch_job_events (job_id, workflow_id, seq, event, data) VALUES (%s, %s, %s, 'stage', %s)",
                    [job["id"], job["workflow_id"], seq, as_jsonb({"stage": stage})])
    return {"running": preset, "stage": stage}


def loader_complete(case_uid: str, preset: str) -> dict:
    """What a successful generation leaves behind: a new current analysis, the job succeeded."""
    from Backend.research.source_version import current_source_version

    case = fetch_one("SELECT id, case_uid FROM legal_cases WHERE case_uid = %s", [case_uid])
    source = current_source_version(case_uid)
    job = _active_job(case_uid, preset)
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT COALESCE(max(analysis_version), 0) + 1 AS v FROM research_analyses "
                    "WHERE case_uid = %s AND preset = %s", [case_uid, preset])
        version = cur.fetchone()["v"]
        cur.execute("SELECT id FROM research_analyses WHERE case_uid = %s AND preset = %s AND status = 'current'",
                    [case_uid, preset])
        old = cur.fetchone()
        new_id = None
        if old:
            cur.execute("UPDATE research_analyses SET status = 'historical' WHERE id = %s", [old["id"]])
        new_id = _analysis(cur, case, source, preset, version, "current",
                           f"- FIXTURE loader analysis of {preset}, version {version}: the appeal was allowed.", [],
                           generated_ago="0 seconds")
        if old:
            cur.execute("UPDATE research_analyses SET superseded_by = %s WHERE id = %s", [new_id, old["id"]])
        if job:
            cur.execute("UPDATE orch_jobs SET status = 'succeeded', finished_at = NOW(), locked_by = NULL, "
                        "locked_until = NULL, result = %s, updated_at = NOW() WHERE id = %s",
                        [as_jsonb({"outcome": "committed", "preset": preset, "analysis_version": version}), job["id"]])
            cur.execute("DELETE FROM orch_queue_items WHERE job_id = %s", [job["id"]])
    return {"completed": preset, "analysis_version": version, "job": bool(job)}


def loader_fail(case_uid: str, preset: str) -> dict:
    job = _active_job(case_uid, preset)
    if not job:
        return {"error": "no active job"}
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE orch_jobs SET status = 'failed', error_code = 'internal', error_detail = 'fixture failure', "
                    "finished_at = NOW(), locked_by = NULL, locked_until = NULL, updated_at = NOW() WHERE id = %s",
                    [job["id"]])
        cur.execute("DELETE FROM orch_queue_items WHERE job_id = %s", [job["id"]])
    return {"failed": preset}


def seed_review() -> dict:
    from Backend.healing import corrections
    from Backend.healing.detector import Passage, Proposal
    from Backend.healing.fields import SUBSTANTIVE
    from Backend.research.source_version import current_source_version

    case = pick_case()
    source = current_source_version(case["case_uid"])
    raw = fetch_one("SELECT case_title, petitioner, respondent FROM legal_cases WHERE id = %s", [case["id"]])

    def propose(field: str, value: str, text: str, confidence: float):
        start = text.find(value)
        return corrections.propose(
            Proposal(field=field, current_value=raw.get(field), suggested_value=value, correction_class=SUBSTANTIVE,
                     confidence=confidence, reason=f"The judgment's title block names the {field.replace('_', ' ')} so.",
                     passage=Passage(ref="E1", text=text, paragraph_uid=None, paragraph_number=1, page_number=1),
                     quote=value, highlight={"start": start, "end": start + len(value)}, evidence_match="exact"),
            case_id=case["id"], case_uid=case["case_uid"], source=source, model_version="ollama:fixture-model",
        )

    title = "Reviewfix Industries Limited vs Union of Testland"
    a = propose("case_title", title,
                f"IN THE HIGH COURT OF TESTLAND. Writ Petition No. 5 of 2020. {title}. Judgment delivered on 4 May 2021.",
                0.72)
    b = propose("respondent", "Union of Testland",
                "... Reviewfix Industries Limited ... Petitioner Versus Union of Testland ... Respondent", 0.91)
    # A proposal with no supporting passage at all: the screen must refuse to
    # approve it, and so must the backend.
    execute(
        """
        INSERT INTO metadata_correction_candidates (correction_uid, case_id, case_uid, field_name, current_value,
            suggested_value, confidence, source, reason, status, evidence, raw_data)
        VALUES (gen_random_uuid(), %s, %s, 'court_name', 'x', 'High Court of Testland', 0.95, 'self_healing',
                'no evidence fixture', 'pending', '{}'::jsonb, %s)
        """,
        [case["id"], case["case_uid"], as_jsonb({"fixture": TAG, "correction_class": "substantive"})],
    )
    bare = fetch_one(
        "SELECT correction_uid FROM metadata_correction_candidates WHERE case_uid = %s AND field_name = 'court_name'",
        [case["case_uid"]],
    )
    return {
        "case_uid": case["case_uid"],
        "title": {"uid": str(a["correction_uid"]), "value": title, "original": raw.get("case_title")},
        "respondent": {"uid": str(b["correction_uid"]), "value": "Union of Testland"},
        "bare": {"uid": str(bare["correction_uid"])},
    }


def main() -> int:
    init_pool()
    command = sys.argv[1] if len(sys.argv) > 1 else ""
    if command == "archive":
        print(json.dumps(seed_archive()))
    elif command == "review":
        print(json.dumps(seed_review()))
    elif command == "resolved":
        row = fetch_one(f"SELECT resolved_{sys.argv[3]} AS v FROM v_resolved_cases WHERE case_uid = %s", [sys.argv[2]])
        print(json.dumps({"value": None if not row or row["v"] is None else str(row["v"])}))
    elif command == "fingerprint":
        row = fetch_one("SELECT md5(row_to_json(c)::text) AS h FROM legal_cases c WHERE case_uid = %s", [sys.argv[2]])
        print(json.dumps({"fingerprint": row["h"]}))
    elif command == "archive-full":
        print(json.dumps(seed_archive_full()))
    elif command == "loader-jobs":
        print(json.dumps(loader_jobs(sys.argv[2])))
    elif command == "loader-run":
        print(json.dumps(loader_run(sys.argv[2], sys.argv[3], sys.argv[4])))
    elif command == "loader-complete":
        print(json.dumps(loader_complete(sys.argv[2], sys.argv[3])))
    elif command == "loader-fail":
        print(json.dumps(loader_fail(sys.argv[2], sys.argv[3])))
    elif command == "cleanup":
        cleanup(sys.argv[2])
        print(json.dumps({"cleaned": sys.argv[2]}))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
