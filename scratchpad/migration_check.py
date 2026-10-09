"""Migration check — no feature bypasses the Request Manager.

  * a static scan of every mounted router: no HTTP handler calls the model, a
    corpus search, text extraction, PDF rendering or a drafting commit directly —
    except inside the `if not enforced()` rollback branch;
  * nothing outside `llm/` and `orchestration/` calls the Ollama transport or takes
    the model gate itself;
  * each migrated endpoint creates exactly one job (or one workflow) of the right
    operation, queue class and execution mode;
  * SSE frames are unchanged apart from `job_id` on stage frames (and on RAG's `meta`);
  * `ORCHESTRATION_ENFORCED=false` restores the direct path, creating no job;
  * `legal_cases` is never written.

The model, the corpus searches and PDF rendering are faked, so this checks the
routing, not the features. Self-cleaning.

    python Backend/scratchpad/migration_check.py
"""
from __future__ import annotations

import re

import ast
import json

from orchestration_fixture import Suite, parse

suite = Suite("migration")

from fastapi.testclient import TestClient  # noqa: E402

from Backend.config import get_settings  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one  # noqa: E402
from Backend.orchestration import workers  # noqa: E402

BACKEND = __import__("pathlib").Path(__file__).resolve().parents[1]

ROUTER_FILES = ["main.py", "drafting/drafting_router.py", "rag/router.py", "research/router.py", "search/search_router.py",
                "boolean/router.py", "documents/router.py", "healing/router.py", "cases/router.py", "precedent/router.py",
                "traditional/router.py", "workspaces/router.py", "sessions/router.py", "artifacts/router.py",
                "admin/router.py", "study/router.py"]
EXPENSIVE = {
    "generate_llm_completion", "stream_llm_completion", "generate_llm_answer", "stream_llm_answer",
    "generate_background_completion", "run_research", "run_search", "boolean_search", "route_query", "extract_text",
    "export_draft_pdf", "generate_answer", "build_context_pack", "perform_search", "perform_boolean_search",
    "corpus_answer", "stream_frames", "render_pdf", "_commit_refine", "_finalise_generate", "_prepare_generate",
    "extract_document", "_legacy_ingest", "answer_question",
}


def _call_names(node: ast.AST) -> list[tuple[str, int]]:
    out = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            fn = sub.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            if name:
                out.append((name, sub.lineno))
    return out


def _rollback_lines(fn: ast.AST) -> set[int]:
    """Lines inside `if not rm.enforced():` / `if rm.enforced(): ... else:` branches."""
    lines: set[int] = set()
    for sub in ast.walk(fn):
        if isinstance(sub, ast.If) and "enforced" in ast.unparse(sub.test):
            negated = isinstance(sub.test, ast.UnaryOp) and isinstance(sub.test.op, ast.Not)
            legacy = sub.body if negated else sub.orelse
            for stmt in legacy:
                for n in ast.walk(stmt):
                    if hasattr(n, "lineno"):
                        lines.add(n.lineno)
        if isinstance(sub, ast.IfExp) and "enforced" in ast.unparse(sub.test):
            for n in ast.walk(sub.orelse):
                if hasattr(n, "lineno"):
                    lines.add(n.lineno)
    return lines


def _handlers(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                text = ast.unparse(dec)
                if text.startswith(("router.", "app.")) and any(v in text for v in (".post(", ".get(", ".put(", ".patch(", ".delete(")):
                    yield node
                    break


try:
    # ------------------------------------------------------------------
    suite.section("[1] The golden rule, statically")
    violations = []
    handlers = 0
    for rel in ROUTER_FILES:
        path = BACKEND / rel
        if not path.exists():
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        module_functions = {n.name: n for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        for handler in _handlers(tree):
            handlers += 1
            allowed = _rollback_lines(handler)
            for name, line in _call_names(handler):
                if line in allowed:
                    continue
                if name in EXPENSIVE:
                    violations.append(f"{rel}:{line} {handler.name} calls {name}")
                # A handler calling a module helper that itself does expensive work.
                helper = module_functions.get(name)
                if helper is not None and not name.startswith("_legacy") and name not in ("_run_blocking", "_stream_job", "_submit"):
                    inner = [n for n, _ in _call_names(helper) if n in EXPENSIVE]
                    helper_allowed = _rollback_lines(helper)
                    inner = [n for n, ln in _call_names(helper) if n in EXPENSIVE and ln not in helper_allowed]
                    if inner:
                        violations.append(f"{rel}:{line} {handler.name} -> {name} calls {sorted(set(inner))}")
    suite.check(f"no HTTP handler calls expensive work directly ({handlers} handlers scanned)", not violations,
                "; ".join(violations[:6]))

    transport = []
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith((".venv/", "llm/", "orchestration/", "scratchpad/", "scripts/")):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for needle in ("adapter._call_ollama_blocking", "adapter._stream_ollama", "import _call_ollama_blocking",
                       "import _stream_ollama", "get_gate().acquire", "_call_fallback_blocking"):
            if needle in text:
                transport.append(f"{rel}: {needle}")
    suite.check("nothing outside llm/ and orchestration/ reaches the model transport or the gate", not transport, transport)

    import sys as _sys

    from Backend.main import app as _app  # noqa: F401 — import every mounted router

    direct = []
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith((".venv/", "llm/", "scratchpad/")) or rel == "config.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "11434" in text or "/api/chat" in text or "/api/generate" in text:
            module = "Backend." + rel[:-3].replace("/", ".")
            direct.append((module, module in _sys.modules))
    suite.check("the only modules that call Ollama over HTTP themselves are not mounted by the app",
                not any(loaded for _, loaded in direct), [m for m, loaded in direct if loaded] or [m for m, _ in direct])
    healing_worker = (BACKEND / "healing" / "worker.py").read_text(encoding="utf-8")
    suite.check("the dedicated healing worker loop is gone (healing runs on the AI pool)", "class HealingWorker" not in healing_worker)
    suite.check("the in-memory jobs module is gone", not (BACKEND / "jobs" / "router.py").exists())

    # ------------------------------------------------------------------
    suite.section("[2] Each migrated endpoint becomes exactly one job of the right kind")
    from Backend.boolean import router as boolean_router
    from Backend.drafting import drafting_router
    from Backend.main import app
    from Backend.research import service
    from Backend.search import search_router
    import Backend.retrieval.router as retrieval_router

    fingerprint_case = fetch_one(
        "SELECT s.case_uid FROM legal_semantic_chunks s GROUP BY s.case_uid HAVING count(*) BETWEEN 8 AND 40 "
        "ORDER BY s.case_uid LIMIT 1")["case_uid"]
    legal_before = fetch_one("SELECT md5(row_to_json(c)::text) AS h FROM legal_cases c WHERE case_uid = %s",
                             [fingerprint_case])["h"]
    fake_search = {"results": [], "total": 0, "diagnostics": {"fake": True}}
    patches = [
        (service, "_generate", lambda prompt, preset, priority: ("- Held [E1].", None)),
        (search_router, "run_search", lambda *a, **k: dict(fake_search)),
        (boolean_router, "boolean_search", lambda *a, **k: {**fake_search, "tsquery": "a & b"}),
        (retrieval_router, "run_search", lambda *a, **k: dict(fake_search)),
        (drafting_router, "stream_llm_completion", lambda prompt, **kw: iter(["<h2>PRAYER</h2>", "<p>Grant bail.</p>"])),
        (drafting_router, "generate_llm_completion", lambda prompt, **kw: "<h2>PRAYER</h2><p>Grant bail.</p>"),
        (drafting_router, "export_draft_pdf", lambda **kw: {"status": "fallback", "message": "rendering faked"}),
    ]
    import Backend.rag.router as rag_router

    patches.append((rag_router, "stream_llm_answer", lambda *a, **k: iter(["## Key Points\n", "Held."])))
    patches.append((rag_router, "build_context_pack", lambda q, **k: {"query": q, "evidence": [], "semantic_chunks": [],
                                                                     "search": {"diagnostics": {}}}))
    import Backend.study.service as study_service

    patches.append((study_service, "stream_llm_completion", lambda prompt, **kw: iter(["Bail may be granted. ", "[E1]"])))
    patches.append((study_service, "build_context_pack", lambda q, **k: {"evidence": [
        {"evidence_id": "E1", "case_uid": str(fingerprint_case), "case_title": "A v. B", "paragraph_id": 1,
         "paragraph_number": 1, "text": "Bail may be granted."}]}))
    originals = [(mod, name, getattr(mod, name)) for mod, name, _ in patches]
    for mod, name, value in patches:
        setattr(mod, name, value)
    workers.start()
    client = TestClient(app)
    artifact_uids: list[str] = []
    try:
        def jobs_since(mark: int) -> list[dict]:
            return fetch_all("SELECT operation, queue_class, execution_mode, status FROM orch_jobs WHERE id > %s ORDER BY id",
                             [mark])

        def mark() -> int:
            return fetch_one("SELECT COALESCE(max(id), 0) AS m FROM orch_jobs")["m"]

        def expect(label: str, method: str, path: str, operation: str, queue_class: str, mode: str, **kw):
            m = mark()
            response = getattr(client, method)(path, **kw)
            created = [j for j in jobs_since(m) if not j["operation"].startswith("metadata.")]
            ok = response.status_code in (200, 202) and len(created) == 1 and created[0]["operation"] == operation \
                and created[0]["queue_class"] == queue_class and created[0]["execution_mode"] == mode
            suite.check(f"{label} → {operation} ({queue_class}, {mode})", ok,
                        f"HTTP {response.status_code} {[j['operation'] for j in created]} {response.text[:80] if not ok else ''}")
            return response

        expect("POST /research", "post", "/research", "research.preset", "ai", "attached",
               json={"query": "Key Points", "case_uid": fingerprint_case, "preset": "key-points"})
        expect("POST /rag/answer", "post", "/rag/answer", "rag.answer", "ai", "attached",
               json={"query": "What was held?", "case_uid": fingerprint_case, "facet": "key-points"})
        r = expect("POST /rag/answer/stream", "post", "/rag/answer/stream", "rag.answer_stream", "ai", "attached",
                   json={"query": "bail conditions"})
        rag_frames = [parse(f + "\n\n") for f in r.text.split("\n\n") if f.strip()]
        suite.check("RAG stream frames unchanged: meta first (now carrying job_id), then tokens, sections, done",
                    rag_frames[0][0] == "meta" and rag_frames[0][1].get("job_id") and rag_frames[-1][0] == "done"
                    and "section" in [e for e, _ in rag_frames], [e for e, _ in rag_frames][:6])
        r = expect("POST /study/answer/stream", "post", "/study/answer/stream", "study.answer", "ai", "attached",
                   json={"question": "zzqx-migration-check what is bail"})
        study_frames = [parse(f + "\n\n") for f in r.text.split("\n\n") if f.strip()]
        suite.check("study stream frames: stages carrying the job id, tokens, then done with the answer",
                    study_frames[0][0] == "stage" and study_frames[0][1].get("job_id") and study_frames[-1][0] == "done"
                    and "token" in [e for e, _ in study_frames] and study_frames[-1][1].get("answer"),
                    [e for e, _ in study_frames][:6])
        expect("POST /search/normal", "post", "/search/normal", "search.normal", "heavy", "attached", json={"query": "bail"})
        expect("POST /search/research", "post", "/search/research", "search.research", "heavy", "attached", json={"query": "bail"})
        expect("POST /boolean/search", "post", "/boolean/search", "search.boolean", "heavy", "attached", json={"query": "bail AND cruelty"})
        expect("POST /chat", "post", "/chat", "search.chat", "heavy", "attached", json={"query": "bail", "mode": "normal"})
        # The streaming search routes are a new VIEW of the same operations, so
        # each must still create exactly one job of the operation that already
        # existed. A stream route that registered its own would have its own
        # authorize hook and its own quota -- a second path to the same work.
        # Phase reporting is asserted in `search_stream_check`, against the real
        # search -- `run_search` is stubbed here, so a stub that ignores
        # `on_phase` would make any assertion about stages meaningless.
        expect("POST /search/research/stream", "post", "/search/research/stream", "search.research",
               "heavy", "attached", json={"query": "bail"})
        expect("POST /boolean/search/stream", "post", "/boolean/search/stream", "search.boolean",
               "heavy", "attached", json={"query": "bail AND cruelty"})

        draft_request = {"draft_type": "bail_regular", "title": "Migration check draft",
                         "instructions": "Regular bail for the applicant.", "use_evidence": False}
        r = expect("POST /drafting/generate", "post", "/drafting/generate", "drafting.generate", "ai", "attached",
                   json=draft_request)
        if r.status_code == 200:
            artifact_uids.append(r.json()["artifact"]["artifact_uid"])
        r = expect("POST /drafting/generate/stream", "post", "/drafting/generate/stream", "drafting.generate", "ai", "attached",
                   json=draft_request)
        gen_frames = [parse(f + "\n\n") for f in r.text.split("\n\n") if f.strip()]
        names = [e for e, _ in gen_frames]
        suite.check("generate stream frames unchanged: stage (with job_id) → token … → done",
                    names[0] == "stage" and gen_frames[0][1].get("job_id") and "token" in names and names[-1] == "done"
                    and [d["stage"] for e, d in gen_frames if e == "stage"][:2] == ["preparing", "generating"], names[:5])
        if names and names[-1] == "done":
            artifact_uids.append(gen_frames[-1][1]["artifact"]["artifact_uid"])
            uid = artifact_uids[-1]
            expect("POST /drafting/refine", "post", "/drafting/refine", "drafting.refine", "ai", "attached",
                   json={"artifact_uid": uid, "instruction": "Make the prayer firmer"})
            expect("POST /drafting/refine/stream", "post", "/drafting/refine/stream", "drafting.refine", "ai", "attached",
                   json={"artifact_uid": uid, "instruction": "Make the prayer firmer still"})
            expect("POST /drafting/review/stream", "post", "/drafting/review/stream", "drafting.review", "ai", "attached",
                   json={"artifact_uid": uid})
            expect("POST /drafting/export-pdf", "post", "/drafting/export-pdf", "drafting.export_pdf", "heavy", "attached",
                   json={"artifact_uid": uid})

        m = mark()
        r = client.post("/documents/upload", files={"file": ("migration-check.txt", b"On 1 May 2020 the FIR was lodged.", "text/plain")})
        created = jobs_since(m)
        suite.check("POST /documents/upload → one documents.ingest workflow (extract on HEAVY, detached)",
                    r.status_code == 200 and r.json().get("workflow_id")
                    and [j["operation"] for j in created] == ["documents.extract", "documents.timeline", "documents.issues",
                                                              "documents.finalise"]
                    and created[0]["queue_class"] == "heavy" and all(j["execution_mode"] == "detached" for j in created),
                    [j["operation"] for j in created])
        doc_uid = r.json().get("document_uid") if r.status_code == 200 else None

        expect("POST /research/refresh", "post", "/research/refresh", "research.generate", "ai", "detached",
               json={"case_uid": fingerprint_case, "presets": ["key-points"]})

        # ------------------------------------------------------------------
        suite.section("[3] The rollback switch")
        settings = get_settings()
        settings.orchestration_enforced = False
        try:
            m = mark()
            r = client.post("/search/normal", json={"query": "bail"})
            suite.check("ORCHESTRATION_ENFORCED=false: the direct path answers and no job is created",
                        r.status_code == 200 and not jobs_since(m), r.status_code)
        finally:
            settings.orchestration_enforced = True

        suite.section("[4] The original judgments")
        legal_after = fetch_one("SELECT md5(row_to_json(c)::text) AS h FROM legal_cases c WHERE case_uid = %s",
                                [fingerprint_case])["h"]
        suite.check("legal_cases was never written", legal_after == legal_before)
    finally:
        for mod, name, value in originals:
            setattr(mod, name, value)
        workers.stop()
        # The study answer above was committed, so it left a session.
        execute("DELETE FROM workspace_messages WHERE session_id IN (SELECT id FROM workspace_sessions "
                "WHERE session_type = 'study' AND metadata->>'query' LIKE 'zzqx-migration-check%%')")
        execute("DELETE FROM workspace_sessions WHERE session_type = 'study' "
                "AND metadata->>'query' LIKE 'zzqx-migration-check%%'")
        for uid in artifact_uids:
            execute("DELETE FROM notifications WHERE entity_type = 'workspace_artifact' AND entity_uid = %s", [uid])
            execute("DELETE FROM workspace_artifacts WHERE artifact_uid::text = %s", [uid])
        if doc_uid:
            row = fetch_one("SELECT id, storage_path FROM workspace_documents WHERE document_uid = %s", [doc_uid])
            if row:
                execute("DELETE FROM notifications WHERE entity_type = 'workspace_document' AND entity_uid = %s", [doc_uid])
                execute("DELETE FROM workspace_document_chunks WHERE document_id = %s", [row["id"]])
                execute("DELETE FROM workspace_documents WHERE id = %s", [row["id"]])
        execute("DELETE FROM search_events WHERE query IN ('bail', 'bail AND cruelty') AND created_at > NOW() - INTERVAL '30 minutes'"
                ) if fetch_one("SELECT to_regclass('public.search_events') AS t")["t"] else None
        execute("UPDATE research_analyses SET superseded_by = NULL WHERE case_uid = %s AND created_at > NOW() - INTERVAL '30 minutes'",
                [fingerprint_case])
        execute("DELETE FROM research_analyses WHERE case_uid = %s AND created_at > NOW() - INTERVAL '30 minutes'",
                [fingerprint_case])
        execute("DELETE FROM research_load_events WHERE case_uid = %s AND created_at > NOW() - INTERVAL '30 minutes'",
                [fingerprint_case])

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    suite.finish()
