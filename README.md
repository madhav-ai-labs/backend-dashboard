# Madhav-ai Backend v5

Production-grade, local-testable FastAPI backend for the Madhav-ai legal productivity OS. Runs independently from the `database/` folder. Assumes PostgreSQL schema v4 already exists and is seeded.

---

## Project layout

```
project/
  Backend/         ← this package
    .env
    main.py
    ...
  database/        ← separate; not touched by this backend
    schema/
    ingestion/
    embeddings/
  tests/
    test_smoke.py
```

The backend reads only `Backend/.env`. The database folder keeps its own `.env` for importers and scripts.

---

## Requirements

- Python 3.11+
- PostgreSQL 14+ with schema v4 applied
- Extensions: `pg_trgm`, `unaccent` (required); `vector` (optional, for semantic search)

---

## Setup

```powershell
cd project
python -m venv .venv
.\.venv\Scripts\activate
pip install -r Backend/requirements.txt
copy Backend\.env.example Backend\.env
```

Edit `Backend/.env` — at minimum set your DB password:

```env
DB_HOST=localhost
DB_PORT=5432
DB_NAME=madhav_ai
DB_USER=postgres
DB_PASSWORD=your_password
AUTH_DISABLED=true
```

---

## Run

From the project root (not inside `Backend/`):

```powershell
uvicorn Backend.main:app --reload --host 0.0.0.0 --port 8000
```

Open in browser:

```
http://localhost:8000/docs          ← interactive API explorer
http://localhost:8000/health        ← quick liveness check
http://localhost:8000/admin/health/full  ← DB + feature flags status
```

---

## Run tests

```powershell
# There is no tests/ directory. The checks that exist are:
python Backend/scripts/test_parse_inputs.py     # query parsing + case-number normalisation
python Backend/scripts/research_check.py        # Research Mode retrieval, case_uid isolation
python Backend/scratchpad/account_check.py      # account + notification endpoints (AUTH_DISABLED=true)
python Backend/scratchpad/auth_check.py         # sign-in flow      (AUTH_DISABLED=false)
```

The smoke tests verify startup, imports, and route registration. Boolean parser and RAG guardrail unit tests run without a live DB. If runtime DB dependencies are not installed, app-level smoke tests skip cleanly instead of failing falsely.

---

## Environment flags

| Variable | Default | Purpose |
|---|---|---|
| `AUTH_DISABLED` | `true` | Skip auth; create local dev org/user automatically |
| `ENABLE_LLM` | `false` | Gate LLM calls; returns `enrichment_missing` when off |
| `ENABLE_EMBEDDINGS` | `false` | Gate embedding generation |
| `ENABLE_OCR` | `false` | Gate OCR for scanned PDFs |
| `MEMORY_BRIDGE_ENABLED` | `false` | Forward session messages to memory backend |
| `JOB_RUNNER_MODE` | `local` | `local` = FastAPI BackgroundTasks; `external` = future Celery/RQ |
| `CORS_ORIGINS` | `http://localhost:3000,...` | Comma-separated allowed origins; `*` auto-disables credentials |

---

## API reference

### Search

```
POST /search
POST /search/normal
POST /search/research
GET  /search/suggest?q=...
```

Supports inline field syntax in the query string:

| Syntax | Example |
|---|---|
| Exact phrase | `"natural justice"` |
| Proximity | `delay NEAR/5 fir` |
| Ordered proximity | `"natural justice" PRE/10 hearing` |
| Court filter | `court:Supreme` |
| Year filter | `year:2021` or `from:2015 to:2022` |
| Act filter | `act:IPC` |
| Section filter | `section:302` |
| Judge filter | `judge:Chandrachud` |
| Party filter | `party:State` |
| Negative filter | `NOT dismissed` or `-delay` |
| Citation | `citation:AIR 2020 SC 100` |

Filters can also be passed as a `filters` object in the JSON body instead of inline.

### Boolean Search

```
POST /boolean/search
```

Full Boolean operators: `AND`, `OR`, `NOT`, parentheses, quoted phrases.

```json
{
  "query": "(\"anticipatory bail\" OR \"section 438\") AND \"reasons recorded\" NOT dismissed",
  "filters": { "court": "Supreme" },
  "limit": 20
}
```

Invalid expressions return a safe `warnings` array instead of a Postgres error.

### Cases

```
GET /cases
GET /cases/{case_uid}
GET /cases/{case_uid}/viewer
GET /cases/{case_uid}/paragraphs
GET /cases/{case_uid}/citations
GET /cases/{case_uid}/relationships
GET /cases/{case_uid}/authority
GET /cases/{case_uid}/pdf
```

Case viewer uses `v_resolved_cases` and `llm_case_enrichments` — healed metadata where available, raw fields as fallback.

### Workspaces

```
POST   /workspaces
GET    /workspaces
GET    /workspaces/{matter_uid}
PATCH  /workspaces/{matter_uid}
GET    /workspaces/{matter_uid}/sections
POST   /workspaces/{matter_uid}/sections/{section}
```

Valid section names: `notes`, `timeline`, `issues`, `evidence_map`, `contradictions`, `hearing_prep`, `saved_cases`, `saved_paragraphs`.

### Sessions

```
POST /sessions
GET  /sessions
GET  /sessions/{session_uid}
POST /sessions/{session_uid}/messages
GET  /sessions/{session_uid}/messages
POST /sessions/{session_uid}/branch
```

Memory bridge is called via a FastAPI `BackgroundTask` so a slow or offline memory backend never blocks the response.

### RAG guardrails

```
POST /rag/answer
```

**Rule:** no retrieved evidence = no legal answer. Every response includes `evidence[]`, `citations[]`, `unsupported_claims[]`, and `verification_status`.

`verification_status` values:

| Value | Meaning |
|---|---|
| `verified` | All claims backed by retrieved paragraphs |
| `weak` | Evidence retrieved but confidence is low |
| `insufficient_evidence` | No usable evidence found; answer blocked |

### Precedent

```
GET /precedent/{case_uid}
GET /precedent/{case_uid}/chain
GET /precedent/{case_uid}/treatment
```

Treatment analysis reads `case_relationships` and `case_authority_scores` — deterministic, no LLM required. Returns `risk_level`: `low`, `medium`, or `high`, plus counts of positive/negative/neutral treatment signals.

### Artifacts and drafting

```
POST  /artifacts
GET   /artifacts
GET   /artifacts/{artifact_uid}
PATCH /artifacts/{artifact_uid}
GET   /artifacts/{artifact_uid}/export/md
GET   /artifacts/{artifact_uid}/export/docx
POST  /drafting/generate
```

### Documents (private)

```
POST /documents/upload
GET  /documents
GET  /documents/{document_uid}
GET  /documents/{document_uid}/chunks
```

Uploaded documents are stored in `workspace_documents` / `workspace_document_chunks`. They are completely separate from the public legal corpus. Supports PDF, DOCX, and plain text. OCR is disabled by default (`ENABLE_OCR=false`).

Upload size is enforced: files exceeding `MAX_UPLOAD_MB` are rejected with HTTP 413 before full ingestion.

### Traditional mode

```
GET /traditional/courts
GET /traditional/years
GET /traditional/acts
GET /traditional/sections
```

### Admin and monitoring

```
GET /admin/health/full
GET /admin/db/stats
GET /admin/db/stats?exact=true
GET /admin/search/status
GET /admin/embeddings/status
GET /admin/healing/stats
```

`/admin/db/stats` uses `pg_stat_user_tables` approximate counts by default. Pass `?exact=true` only on small local DBs — `COUNT(*)` on million-row paragraph tables is expensive.

### Background jobs

```
GET  /jobs
POST /jobs
```

Supported job types:

| `job_type` | Required payload field | What it does |
|---|---|---|
| `noop` | — | Smoke test the job runner |
| `enrich_case` | `case_uid` | Fetch/cache case enrichments |
| `precedent_analysis` | `case_uid` | Run treatment analysis |
| `workspace_analysis` | `matter_uid` | Workspace analysis hook |
| `document_parse` | `document_uid` | Document re-parse hook |

Unsupported job types are rejected immediately with a `rejected` status and a list of valid types — no silent fallthrough to noop.

---

## Self-healing search

Search follows this resolution order on every request:

1. Normalize query
2. Exact citation match
3. Alias / query-case mapping lookup (`v_case_search_aliases`)
4. Metadata FTS (`case_title`, `petitioner`, `respondent`, `summary`)
5. Paragraph FTS (`legal_paragraphs`)
6. Phrase search (for quoted terms)
7. Proximity search (for `NEAR/n` and `PRE/n` operators)
8. Fuzzy title fallback (if no results yet)
9. Merge, deduplicate, rank by score + authority
10. Store search learning event (`search_learning_events`)

Healed aliases and query mappings get priority over raw FTS results. If a user searches a known alias, the correct canonical case is boosted to the top.

---

## Auth

Authentication is **built** -- password sign-in, sessions, TOTP two-factor, backup codes, account
lockout and a session guard over every non-exempt route. It is gated behind a single flag so local
development does not need a login:

```env
AUTH_DISABLED=true
DEV_USER_EMAIL=dev@madhav-ai.local
DEV_ORG_SLUG=madhav-local-dev
```

Set `AUTH_DISABLED=false` to enforce it. `get_settings()` is `@lru_cache`d, so that needs a full
restart, not `--reload`. Note the auto-created dev user has no password: run
`python Backend/scripts/set_user_password.py` before flipping the flag, or you cannot sign in as it.

RBAC (roles beyond `owner`/`member`) is still not implemented.

---

## What is not included

- `database/` schema, ingestion, or embeddings pipeline
- Separate memory backend
- RBAC beyond the owner/member roles already stored on `organization_members`
- Redis, Celery, or any cloud queue
- Paid LLM dependency (all LLM calls are gated behind `ENABLE_LLM=false`)
- Production deployment files (Docker, nginx, etc.)

---

## Known limitations (intentional)

| Area | Status |
|---|---|
| RBAC | Roles are stored but not enforced; authentication itself is implemented |
| LLM enrichments | Off by default; returns `enrichment_missing` |
| Semantic vector search | Optional; requires embeddings pre-generated by `database/` pipeline |
| Background jobs | Lightweight local runner; swap for Celery/RQ later without API changes |
| OCR | Disabled; enable with `ENABLE_OCR=true` and install `pytesseract` |
