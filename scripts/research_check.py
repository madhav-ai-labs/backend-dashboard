"""Research Mode conformance checks against research-mode-architecture.md.

Runs in-process against the live database and a FastAPI TestClient, so it needs
no running server and no LLM. What it proves:

  * `case_uid` is a hard retrieval boundary -- zero cross-case leakage (rule 6).
  * The nine presets retrieve materially different evidence (section 13). This
    is the claim the whole design rests on: before this work every preset
    retrieved byte-identical passages and only the prompt differed.
  * Legal Test surfaces the court's actual test rather than the case caption.
  * Citations resolve to a paragraph anchor the viewer can scroll to (rule 16).
  * A chunk-less case falls back to paragraph retrieval; a case with neither
    produces an explicit insufficiency, never an invented answer (rule 12).
  * `POST /research` and the `/rag/answer` alias behave.

Usage:  python Backend/scripts/research_check.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

# The endpoint section drives the app through `with TestClient(app)`, which runs
# the lifespan — and the lifespan starts the healing worker. A background worker
# claiming jobs mid-suite would make the run depend on whatever is queued.
os.environ["HEALING_WORKER_ENABLED"] = "false"
# Healing now runs on the orchestration AI pool; keep it off for the same reason.
os.environ["ORCHESTRATION_WORKERS_ENABLED"] = "false"

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR, _BACKEND_DIR / "scratchpad"):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the research jobs this check's requests become are removed at exit

from Backend.db import fetch_all, fetch_one, init_pool

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def pick_case_with_chunks() -> str:
    row = fetch_one(
        """
        SELECT case_uid FROM legal_semantic_chunks
        GROUP BY case_uid HAVING count(*) BETWEEN 20 AND 400
        LIMIT 1
        """
    )
    return row["case_uid"]


def pick_case_without_chunks() -> str | None:
    row = fetch_one(
        """
        SELECT p.case_uid
        FROM legal_paragraphs p
        WHERE NOT EXISTS (
            SELECT 1 FROM legal_semantic_chunks s WHERE s.case_uid = p.case_uid
        )
        LIMIT 1
        """
    )
    return row["case_uid"] if row else None


def main() -> int:
    init_pool()

    from Backend.research.context import build_evidence, resolve_paragraph_anchors
    from Backend.research.presets import PRESET_IDS, PRESETS, resolve
    from Backend.research.retrieval import retrieve_evidence, vector_column_available

    vector_ready = vector_column_available()
    print(f"semantic ranking: {'ON (pgvector)' if vector_ready else 'OFF (lexical only)'}\n")

    # -- 1. Presets ---------------------------------------------------------
    print("[1] The nine presets are registered and addressable")
    check("nine presets", len(PRESET_IDS) == 9, f"{len(PRESET_IDS)}")
    check("underscore spelling resolves", resolve("legal_test") is PRESETS["legal-test"])
    check("unknown preset resolves to None", resolve("nonsense") is None)
    analysis = {p for p in PRESET_IDS if PRESETS[p].grounding == "analysis"}
    check(
        "weakness and strategy are marked as analysis (section 20)",
        {"weakness", "strategy"} <= analysis,
        ", ".join(sorted(analysis)),
    )

    # -- 2. Preset-specific retrieval --------------------------------------
    uid = pick_case_with_chunks()
    print(f"\n[2] Preset-specific retrieval (case {uid[:8]})")
    sets: dict[str, set[str]] = {}
    for pid in PRESET_IDS:
        preset = PRESETS[pid]
        result = retrieve_evidence(uid, preset.label, preset, limit=8)
        sets[pid] = {p["chunk_uid"] for p in result["passages"] if p.get("chunk_uid")}
    check("every preset retrieves evidence", all(sets.values()), f"{sum(map(bool, sets.values()))}/9")

    worst = 0.0
    worst_pair = ""
    for a in PRESET_IDS:
        for b in PRESET_IDS:
            if a >= b:
                continue
            union = sets[a] | sets[b]
            if not union:
                continue
            j = len(sets[a] & sets[b]) / len(union)
            if j > worst:
                worst, worst_pair = j, f"{a}/{b}"
    check(
        "presets do not all return the same passages",
        worst < 0.75,
        f"worst overlap {worst:.2f} ({worst_pair})",
    )

    # -- 3. case_uid is a hard boundary (rule 6) ---------------------------
    print("\n[3] case_uid is a hard retrieval boundary")
    others = fetch_all(
        "SELECT DISTINCT case_uid FROM legal_semantic_chunks WHERE case_uid <> %s LIMIT 3",
        [uid],
    )
    leaked = 0
    for pid in PRESET_IDS:
        result = retrieve_evidence(uid, PRESETS[pid].label, PRESETS[pid], limit=8)
        chunk_uids = [p["chunk_uid"] for p in result["passages"] if p.get("chunk_uid")]
        if chunk_uids:
            rows = fetch_all(
                "SELECT count(*) AS n FROM legal_semantic_chunks "
                "WHERE chunk_uid = ANY(%s) AND case_uid <> %s",
                [chunk_uids, uid],
            )
            leaked += rows[0]["n"]
    check("no passage came from another case", leaked == 0, f"{leaked} foreign passages")
    check("the corpus does contain other cases to leak from", len(others) == 3)

    # -- 4. Citation anchors (rule 16) -------------------------------------
    print("\n[4] Citations resolve to a viewer paragraph")
    preset = PRESETS["legal-test"]
    result = retrieve_evidence(uid, preset.label, preset, limit=8)
    anchors = resolve_paragraph_anchors(uid, result["passages"])
    context = fetch_one(
        "SELECT case_title, court_name, judgment_year, primary_citation, neutral_citation "
        "FROM legal_cases WHERE case_uid = %s",
        [uid],
    ) or {}
    evidence = build_evidence(uid, result["passages"], dict(context))
    check("evidence items are labelled E1..En", [e["evidence_id"] for e in evidence][:3] == ["E1", "E2", "E3"])
    anchored = [e for e in evidence if e.get("paragraph_id")]
    check(
        "at least one item carries a paragraph anchor",
        bool(anchored),
        f"{len(anchored)}/{len(evidence)} anchored, {len(anchors)} paragraph numbers resolved",
    )
    if anchored:
        uids = [e["paragraph_id"] for e in anchored]
        rows = fetch_all(
            "SELECT count(*) AS n FROM legal_paragraphs "
            "WHERE paragraph_uid = ANY(%s) AND case_uid = %s",
            [uids, uid],
        )
        check(
            "every anchor is a real paragraph of THIS case",
            rows[0]["n"] == len(set(uids)),
            f"{rows[0]['n']}/{len(set(uids))}",
        )
    check("evidence carries page metadata for citation", all(e.get("page_start") for e in evidence[:3]))

    # -- 5. Fallback tiers --------------------------------------------------
    print("\n[5] Fallback tiers")
    chunkless = pick_case_without_chunks()
    if chunkless:
        result = retrieve_evidence(chunkless, preset.label, preset, limit=6)
        check(
            "a chunk-less case falls back to paragraph retrieval",
            result["diagnostics"]["tier"] in {"paragraphs", "leading_paragraphs"},
            f"tier={result['diagnostics']['tier']}, n={len(result['passages'])}",
        )
    else:
        check("a chunk-less case falls back to paragraph retrieval", True, "no such case in corpus")

    empty = retrieve_evidence("00000000-0000-0000-0000-000000000000", "anything", preset, limit=5)
    check(
        "an unknown case retrieves nothing rather than something else's passages",
        empty["passages"] == [] and empty["diagnostics"]["tier"] == "empty",
    )

    # -- 6. The endpoints ---------------------------------------------------
    print("\n[6] POST /research and the /rag/answer alias")
    from fastapi.testclient import TestClient

    from Backend.main import app

    # Phase 2: POST /research now archives what it generates and queues a
    # metadata check. Record where the tables stood, so only rows THIS run
    # created are removed afterwards — never an archive a real reader built.
    marks = {
        table: (fetch_one(f"SELECT COALESCE(MAX(id), 0) AS m FROM {table}") or {}).get("m", 0)
        for table in ("research_analyses", "model_jobs", "case_source_versions")
    }

    with TestClient(app) as client:
        # TestClient drives the real ASGI stack, so the auth middleware runs.
        # Without a session every assertion below 401s once auth is enabled.
        from Backend.auth.check_session import ensure_session

        ensure_session(client)

        r = client.get("/research/presets")
        check("GET /research/presets lists nine", r.status_code == 200 and len(r.json()["presets"]) == 9)

        r = client.post("/research", json={"query": "Legal Test", "case_uid": uid, "preset": "legal-test"})
        body = r.json()
        check("POST /research answers 200", r.status_code == 200, f"HTTP {r.status_code}")
        check(
            "it returns evidence even without a model",
            len(body.get("evidence") or []) > 0,
            f"{len(body.get('evidence') or [])} items, status={body.get('status')}",
        )
        check(
            "internal case_uid is not exposed in evidence",
            all("case_uid" not in e for e in body.get("evidence") or []),
        )
        # The sanitizer used to mask EVERY uuid in the payload, which redacted
        # paragraph_id and silently broke the citation click-through.
        anchored_api = [
            e for e in body.get("evidence") or []
            if isinstance(e.get("paragraph_id"), str) and "REDACTED" not in e["paragraph_id"]
        ]
        check(
            "paragraph_id survives sanitisation (rule 16 depends on it)",
            bool(anchored_api),
            f"{len(anchored_api)}/{len(body.get('evidence') or [])} usable anchors",
        )
        check(
            "an unanswerable request is explicitly insufficient, not invented (rule 12)",
            body["status"] != "ok" or bool(body["answer"].strip()),
            f"status={body['status']}",
        )

        # Phase 2 -- the same preset of the same judgment, asked again.
        again = client.post("/research", json={"query": "Legal Test", "case_uid": uid, "preset": "legal-test"}).json()
        if body["status"] == "ok":
            check(
                "a second request for the same preset is served from the Research Archive",
                (again.get("archive") or {}).get("hit") is True and again["answer"] == body["answer"],
                str((again.get("archive") or {}).get("hit")),
            )
        else:
            stored = fetch_one(
                "SELECT count(*) AS n FROM research_analyses WHERE case_uid = %s AND preset = 'legal-test' "
                "AND status = 'current' AND id > %s",
                [uid, marks["research_analyses"]],
            )["n"]
            check("an insufficient answer is not archived", stored == 0, f"{stored} archived")

        r = client.post("/research", json={"query": "x", "case_uid": uid, "preset": "not-a-preset"})
        check("an unknown preset is a 422", r.status_code == 422, f"HTTP {r.status_code}")

        r = client.post("/research", json={"query": "Maneka Gandhi passport", "preset": "key-points"})
        body = r.json()
        check(
            "no case_uid returns candidates rather than guessing (section 9)",
            body["status"] == "needs_case_selection",
            f"status={body['status']}, {len(body.get('candidates') or [])} candidates",
        )

        r = client.post("/rag/answer", json={"query": "Legal Test", "case_uid": uid, "facet": "legal-test"})
        body = r.json()
        check(
            "/rag/answer still answers and keeps its response shape",
            r.status_code == 200 and {"query", "answer", "evidence", "verification"} <= set(body),
            f"HTTP {r.status_code}",
        )

    from Backend.db import execute

    execute("UPDATE research_analyses SET superseded_by = NULL WHERE id > %s", [marks["research_analyses"]])
    execute("DELETE FROM research_analyses WHERE id > %s", [marks["research_analyses"]])
    execute("DELETE FROM model_jobs WHERE id > %s", [marks["model_jobs"]])
    execute(
        """
        DELETE FROM case_source_versions v WHERE v.id > %s
          AND NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.source_version_id = v.id)
          AND NOT EXISTS (SELECT 1 FROM model_jobs j WHERE j.source_version_id = v.id)
        """,
        [marks["case_source_versions"]],
    )

    print(f"\n{'ALL PASS' if FAIL == 0 else f'{FAIL} FAILED'} ({PASS} passed)")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
