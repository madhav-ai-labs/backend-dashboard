"""Research Archive checks — research once, reuse many times, never overwrite.

The claims Phase 2 rests on, each asserted against the live database:

  * the first request for a preset generates and archives it; **the second makes
    no model call at all** and returns the same analysis;
  * a partial archive generates only the preset that is missing;
  * a question asked through a preset's lens is answered but never archived — the
    paragraph-analysis note would otherwise become a judgment's Key Points;
  * a refresh adds a version and keeps the old one intact; a failed refresh
    leaves the current analysis exactly where it was;
  * two users opening the same unarchived tab cost one generation, not two;
  * staleness is derived: a changed source or a later identity correction makes
    an analysis CRITICAL, a formatting correction changes nothing;
  * `legal_cases` is never written.

Retrieval is real. Generation is replaced with a counting fake, so every "zero
model calls" assertion is exact and no generation is paid for.

Self-cleaning: removes every archive row, source version, job and correction
fixture it created for its test case.

    python Backend/scratchpad/archive_check.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

os.environ["HEALING_WORKER_ENABLED"] = "false"

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the jobs this suite's requests become are removed at exit

from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.llm.scheduler import P0, P1  # noqa: E402
from Backend.research import archive, service, source_version  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


init_pool()

# A real, chunked, modest case: retrieval runs for real against it.
CASE = fetch_one(
    """
    SELECT s.case_uid FROM legal_semantic_chunks s
    JOIN legal_cases c ON c.case_uid = s.case_uid
    GROUP BY s.case_uid HAVING count(*) BETWEEN 8 AND 40
    ORDER BY s.case_uid LIMIT 1
    """
)["case_uid"]


class Model:
    """Counts every generation and returns what it is told to."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.answer = "- The court held that the appeal must be allowed [E1].\n- The finding rests on the record [E2]."
        self.delay = 0.0
        self.raise_with: Exception | None = None
        self._lock = threading.Lock()

    def __call__(self, prompt, preset, priority):  # noqa: ANN001
        with self._lock:
            self.calls.append({"preset": preset.id if preset else None, "priority": priority})
        if self.delay:
            time.sleep(self.delay)
        if self.raise_with:
            raise self.raise_with
        return (self.answer, None)


model = Model()
service._generate = model


def research(preset: str, query: str | None = None, **kw):
    label = {p: service.resolve_preset(p).label for p in [preset]}[preset]
    return service.run_research(query if query is not None else label, case_uid=CASE, preset_id=preset, **kw)


def cleanup() -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        cur.execute("UPDATE research_analyses SET superseded_by = NULL WHERE case_uid = %s", [CASE])
        cur.execute("DELETE FROM research_analyses WHERE case_uid = %s", [CASE])
        cur.execute("DELETE FROM model_jobs WHERE case_uid = %s", [CASE])
        cur.execute(
            "DELETE FROM metadata_application_log WHERE case_uid = %s AND evidence->>'fixture' = 'archive_check'",
            [CASE],
        )
        cur.execute(
            "DELETE FROM metadata_correction_candidates WHERE case_uid = %s AND raw_data->>'fixture' = 'archive_check'",
            [CASE],
        )
        cur.execute("DELETE FROM case_source_versions WHERE case_uid = %s", [CASE])


def legal_case_fingerprint() -> str:
    return fetch_one("SELECT md5(row_to_json(c)::text) AS h FROM legal_cases c WHERE case_uid = %s", [CASE])["h"]


def state_of(preset: str) -> str:
    source = source_version.current_source_version(CASE)
    return next(p for p in archive.summary(CASE, source)["presets"] if p["preset"] == preset)["state"]


cleanup()
fingerprint_before = legal_case_fingerprint()

try:
    print(f"\n[1] Research once  (case {CASE[:8]}…)")
    first = research("key-points")
    check("the first request generates", len(model.calls) == 1, f"{len(model.calls)} calls")
    check("and answers normally", first["status"] == "ok" and bool(first["answer"]), first["status"])
    check("it is not reported as an archive hit", first["archive"]["hit"] is False)
    check("the analysis is archived as version 1",
          (archive.get_current(CASE, "key-points") or {}).get("analysis_version") == 1)
    check("provenance names the model and the source version",
          bool(first["archive"]["model_version"]) and first["archive"]["source"]["generated_from"] == 1,
          str(first["archive"]["source"]))

    print("\n[2] …reuse many times")
    before = len(model.calls)
    second = research("key-points")
    check("the second request makes NO model call", len(model.calls) == before, f"{len(model.calls) - before} calls")
    check("it says it came from the archive", second["archive"]["hit"] is True)
    check("and returns the same analysis", second["answer"] == first["answer"])
    check("with its evidence, anchors intact",
          any(isinstance(e.get("paragraph_id"), str) for e in second["evidence"]),
          f"{len(second['evidence'])} evidence items")
    # Evidence names its judgment, so a cited source can be opened; a UUID never
    # appears in the words of the answer or of a passage (`utils/sanitize.py`).
    check("stored evidence says which judgment it is from, and no id appears in prose",
          all(e.get("case_uid") == str(CASE) for e in second["evidence"])
          and str(CASE) not in second["answer"] and all(str(CASE) not in (e.get("text") or "") for e in second["evidence"]))
    third = research("key-points")
    check("a third reader also costs nothing", len(model.calls) == before and third["answer"] == first["answer"])

    print("\n[3] A partial archive fills in only what is missing")
    before = len(model.calls)
    research("legal-test")
    check("a missing preset generates exactly once", len(model.calls) == before + 1)
    source = source_version.current_source_version(CASE)
    states = {p["preset"]: p["state"] for p in archive.summary(CASE, source)["presets"]}
    check("the summary shows both archived presets current",
          states["key-points"] == "current" and states["legal-test"] == "current", str(states))
    check("and the other seven missing", sum(1 for s in states.values() if s == "missing") == 7)
    check("in tab order", [p["preset"] for p in archive.summary(CASE, source)["presets"]][0] == "key-points")

    print("\n[4] A question through a preset's lens is answered, never archived")
    before = len(model.calls)
    para = research("key-points", query="Explain the paragraph about the appellant's delay in filing")
    check("it does run the model — it is a new question", len(model.calls) == before + 1)
    check("and answers it", para["status"] == "ok")
    check("but the archived Key Points are untouched",
          (archive.get_current(CASE, "key-points") or {}).get("analysis_version") == 1)
    check("and no version was added", len(archive.list_versions(CASE, "key-points")) == 1)

    from fastapi.testclient import TestClient  # noqa: E402

    from Backend.main import app  # noqa: E402

    client = TestClient(app)
    before = len(model.calls)
    r = client.post("/rag/answer", json={"query": "Key Points", "case_uid": CASE, "facet": "key-points"})
    check("/rag/answer never reads the archive, even with the preset's own query",
          r.status_code == 200 and len(model.calls) == before + 1, f"HTTP {r.status_code}")
    check("nor writes to it", len(archive.list_versions(CASE, "key-points")) == 1)

    print("\n[5] Refresh adds a version and never overwrites")
    v1 = archive.get_current(CASE, "key-points")
    model.answer = "- A refreshed reading: the appeal is allowed on the delay point [E1]."
    refreshed = research("key-points", refresh=True)
    v2 = archive.get_current(CASE, "key-points")
    check("a refresh generates", refreshed["archive"]["hit"] is False)
    check("the new analysis is version 2 and current", v2["analysis_version"] == 2)
    old = archive.get_version(CASE, "key-points", 1)
    check("version 1 is now historical", old["status"] == "historical")
    check("and records what superseded it", old["superseded_by"] == v2["id"])
    check("its content is exactly what it was", old["answer"] == v1["answer"])
    check("history is listed newest first",
          [v["analysis_version"] for v in archive.list_versions(CASE, "key-points")] == [2, 1])

    print("\n[6] A failed refresh leaves the current analysis alone")
    model.answer = ""
    failed = research("key-points", refresh=True)
    check("the current analysis is still version 2",
          archive.get_current(CASE, "key-points")["analysis_version"] == 2)
    check("the reader keeps seeing it", failed["answer"] == refreshed["answer"])
    check("and is told the refresh failed", (failed.get("refresh") or {}).get("status") == "failed",
          str(failed.get("refresh")))
    check("no claim is left behind", archive.get_generating(CASE, "key-points") is None)

    model.answer = "- irrelevant [E1]."
    model.raise_with = RuntimeError("model exploded")
    try:
        research("key-points", refresh=True)
        check("a generation that raises propagates", False)
    except RuntimeError:
        check("a generation that raises propagates", True)
    model.raise_with = None
    check("the errored attempt is kept, as failed, for diagnosis",
          bool(fetch_one("SELECT 1 FROM research_analyses WHERE case_uid = %s AND preset = 'key-points' AND status = 'failed'", [CASE])))
    check("and version 2 is still current", archive.get_current(CASE, "key-points")["analysis_version"] == 2)

    print("\n[7] Insufficient results are not archived")
    model.answer = ""
    empty = research("weakness")
    check("an empty generation is reported insufficient", empty["status"] == "insufficient_evidence")
    check("nothing was archived for it", archive.get_current(CASE, "weakness") is None)
    check("and no claim is left", archive.get_generating(CASE, "weakness") is None)
    model.answer = "- An analysis [E1]."

    print("\n[8] Two readers, one generation")
    model.delay = 2.0
    before = len(model.calls)
    results: list[dict] = []
    threads = [threading.Thread(target=lambda: results.append(research("citations"))) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    model.delay = 0.0
    check("both got an answer", len(results) == 2 and all(r["status"] == "ok" for r in results))
    check("but the model ran once", len(model.calls) == before + 1, f"{len(model.calls) - before} calls")
    check("and they read the same analysis", results[0]["answer"] == results[1]["answer"])

    print("\n[9] An abandoned claim does not block the preset forever")
    execute(
        """
        INSERT INTO research_analyses (case_uid, preset, analysis_version, status, source_content_hash,
                                       preset_version, created_at)
        VALUES (%s, 'fact-vs-law', 1, 'generating', 'x', 'x', NOW() - INTERVAL '2 days')
        """,
        [CASE],
    )
    before = len(model.calls)
    abandoned = research("fact-vs-law")
    check("a stale claim is reaped and the preset generates", abandoned["status"] == "ok" and len(model.calls) == before + 1)

    print("\n[10] Priority reaches the model")
    model.calls.clear()
    research("strategy", priority=P1)
    check("a background request generates at P1", model.calls and model.calls[-1]["priority"] == P1, str(model.calls))
    research("arguments")
    check("a normal request at P0", model.calls[-1]["priority"] == P0)

    print("\n[11] Staleness is derived, and graded")
    check("a fresh analysis is current", state_of("legal-test") == "current")

    execute("UPDATE research_analyses SET source_content_hash = 'an-older-text' WHERE case_uid = %s AND preset = 'legal-test' AND status = 'current'", [CASE])
    check("a changed judgment text makes it CRITICAL", state_of("legal-test") == "critical")
    prov = archive.summary(CASE, source_version.current_source_version(CASE))["presets"]
    reason = next(p for p in prov if p["preset"] == "legal-test")["provenance"]["staleness"]["reason"] or ""
    check("and says why", "judgment text" in reason, reason)
    current_hash = source_version.current_source_version(CASE)["source_content_hash"]
    execute("UPDATE research_analyses SET source_content_hash = %s WHERE case_uid = %s AND preset = 'legal-test' AND status = 'current'", [current_hash, CASE])

    def correction(field: str, klass: str, status: str = "approved") -> None:
        raw = fetch_one("SELECT id FROM legal_cases WHERE case_uid = %s", [CASE])
        execute(
            """
            INSERT INTO metadata_correction_candidates
                (correction_uid, case_id, case_uid, field_name, current_value, suggested_value,
                 confidence, source, reason, status, raw_data)
            VALUES (gen_random_uuid(), %s, %s, %s, 'old', 'new', 0.9, 'archive_check', 'fixture', %s, %s)
            """,
            [raw["id"], CASE, field, status, as_jsonb({
                "fixture": "archive_check", "correction_class": klass,
                "effective_at": time.strftime("%Y-%m-%dT%H:%M:%S+05:30", time.localtime(time.time() + 5)),
            })],
        )

    def drop_corrections() -> None:
        execute("DELETE FROM metadata_correction_candidates WHERE case_uid = %s AND raw_data->>'fixture' = 'archive_check'", [CASE])

    correction("case_title", "formatting")
    check("a formatting correction after generation changes nothing", state_of("legal-test") == "current")
    drop_corrections()
    correction("petitioner", "substantive")
    check("a substantive identity correction makes it CRITICAL", state_of("legal-test") == "critical")
    drop_corrections()
    correction("case_type", "substantive")
    check("a non-identity metadata correction makes it STALE, not critical", state_of("legal-test") == "stale")
    drop_corrections()
    correction("case_title", "substantive", status="reverted")
    check("reverting an identity correction is as critical as applying one", state_of("legal-test") == "critical")
    drop_corrections()
    correction("case_title", "substantive", status="rejected")
    check("a rejected correction changes nothing", state_of("legal-test") == "current")
    drop_corrections()
    check("and it is current again once the fixture is gone", state_of("legal-test") == "current")

    print("\n[12] The endpoints")
    before = len(model.calls)
    r = client.get(f"/research/archive/{CASE}")
    body = r.json()
    check("GET /research/archive answers", r.status_code == 200 and len(body["presets"]) == 9, f"HTTP {r.status_code}")
    check("reading the archive made no model call", len(model.calls) == before, f"{len(model.calls) - before} calls")
    kp = next(p for p in body["presets"] if p["preset"] == "key-points")
    check("it carries each archived analysis, so a tab renders without its own request",
          bool((kp.get("analysis") or {}).get("answer")) and isinstance(kp["analysis"].get("evidence"), list))
    check("with the judgment named on each piece of carried evidence",
          all(e.get("case_uid") == str(CASE) for e in kp["analysis"]["evidence"]))
    missing_entry = next(p for p in body["presets"] if p["state"] == "missing")
    check("a missing preset carries no analysis", "analysis" not in missing_entry)
    lean = client.get(f"/research/archive/{CASE}", params={"include_content": "false"}).json()
    check("content can be left out", all("analysis" not in p for p in lean["presets"]))
    r = client.get(f"/research/archive/{CASE}/key-points/versions")
    check("versions are listed", r.status_code == 200 and [v["analysis_version"] for v in r.json()["versions"]] == [2, 1])
    r = client.get(f"/research/archive/{CASE}/key-points/versions/1")
    check("an old version can be read", r.status_code == 200 and r.json()["answer"] == first["answer"])
    check("marked historical", r.json()["provenance"]["status"] == "historical")
    check("an unknown version is a 404", client.get(f"/research/archive/{CASE}/key-points/versions/99").status_code == 404)
    check("an unknown preset is a 422", client.get(f"/research/archive/{CASE}/nope/versions").status_code == 422)
    check("an unknown case is a 404", client.get("/research/archive/no-such-case/key-points/versions").status_code == 404)
    r = client.post("/research", json={"query": "Key Points", "case_uid": CASE, "preset": "key-points",
                                       "priority": "urgent"})
    # Priority is computed by the platform (orchestration §14): the field no longer
    # exists, so a client sending one is ignored rather than obeyed.
    job = fetch_one("SELECT priority_class, gate_rank FROM orch_jobs WHERE job_uid::text = %s",
                    [r.json().get("job_id")]) if r.status_code == 200 else None
    check("a client cannot invent a priority", job is not None and job["priority_class"] != "urgent",
          f"HTTP {r.status_code}, {job}")

    print("\n[13] Cost, and the original judgment")
    t0 = time.perf_counter()
    archive.summary(CASE, source_version.current_source_version(CASE))
    elapsed = (time.perf_counter() - t0) * 1000
    check("an archive summary is cheap", elapsed < 1500, f"{elapsed:.0f} ms")
    check("legal_cases was never written", legal_case_fingerprint() == fingerprint_before)
    check("a second source version was not invented by reading",
          fetch_one("SELECT count(*) AS n FROM case_source_versions WHERE case_uid = %s", [CASE])["n"] == 1)
finally:
    cleanup()
    left = fetch_all("SELECT 1 FROM research_analyses WHERE case_uid = %s", [CASE])
    print(f"\n  cleaned up ({len(left)} archive rows left for the test case)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
