# Production Backend v5 — Upgrade Report

## What this upgrade covers

This package upgrades Backend (2) into a production-level, local-testable backend for Madhav-ai schema v4.

**Intentionally excluded:**

- `database/` folder (schema, ingestion, embeddings — kept separate)
- Separate memory backend (optional bridge only)
- Old MVP backend (used as reference only; not merged)
- Auth/RBAC (placeholder flags present; implementation deferred)

---

## Implemented modules

```
Backend/
  search/           Search pipeline — query parsing, FTS, phrase, proximity, fuzzy, citation, party
  boolean/          Separate Boolean Search endpoint with safe parser and tsquery validation
  retrieval/        Normal / research / study mode routing
  cases/            Case viewer using v_resolved_cases and llm_case_enrichments
  workspaces/       Matter workspace system — notes, timeline, issues, evidence, hearing prep
  sessions/         Session management with memory bridge (background task)
  rag/              Evidence-first RAG guardrails — no evidence = no answer
  precedent/        Treatment analysis, authority scoring, citation chain
  artifacts/        Draft/artifact persistence with version history and export
  documents/        Private document upload, parse, chunk (PDF / DOCX / text)
  drafting/         LLM-gated drafting with strategy/template hooks
  traditional/      Court/year/act/section browse endpoints
  services/         Self-healing: case identity resolver, alias learning, metadata healer
  admin/            Health, DB stats, search status, embedding status, healing stats
  jobs/             Local background job runner with dispatch registry
  llm/              LLM gateway (disabled by default; no paid dependency)
  utils/            Text normalization, snippet, proximity helpers
```

---

## Schema v4 tables and views used

### Core legal corpus

| Table / View | Purpose |
|---|---|
| `legal_cases` | Primary case records |
| `legal_paragraphs` | Paragraph-level text with importance scores |
| `legal_semantic_chunks` | Embedding chunks (optional) |
| `legal_citations` | Extracted citation records |
| `case_relationships` | Citing / cited / treatment relationships |
| `case_authority_scores` | Precedent status and authority score |

### Healing layer

| Table / View | Purpose |
|---|---|
| `case_aliases` | Approved alternate names and citation aliases |
| `query_case_mappings` | Learned query → case_uid mappings |
| `metadata_correction_candidates` | Staged corrections; never auto-overwrites `legal_cases` |
| `llm_case_enrichments` | LLM-generated enrichments cached separately |
| `v_resolved_cases` | Resolved/healed display metadata |
| `v_case_search_aliases` | Unified alias/query mapping view used by search |
| `v_healing_layer_stats` | Healing dashboard aggregates |

### Workspace layer

| Table | Purpose |
|---|---|
| `workspace_matters` | Matter/workspace records |
| `workspace_documents` | Uploaded private documents |
| `workspace_document_chunks` | Parsed/chunked private document content |
| `workspace_sessions` | Research/drafting sessions |
| `workspace_messages` | Session message history with evidence links |
| `workspace_artifacts` | Saved drafts and artifacts |

### Learning

| Table | Purpose |
|---|---|
| `search_learning_events` | Search click/open signals for alias learning |

---

## Search pipeline: resolution order

Every search request follows this priority order:

```
1. Normalize query (remove noise, standardize "v", strip operators)
2. Exact citation match (= not ILIKE; avoids false positives on short strings)
3. Alias / query-case mapping lookup via v_case_search_aliases
4. Metadata FTS on legal_cases (case_title, petitioner, respondent, summary)
5. Paragraph FTS on legal_paragraphs
6. Exact phrase search (for quoted terms)
7. Proximity search (for NEAR/n and PRE/n operators; Python word-distance filter)
8. Fuzzy title fallback (pg_trgm similarity; only if no results yet)
9. Merge, deduplicate, rank (score + authority_score)
10. Store search_learning_event
```

Alias/query-mapping results are boosted above raw FTS. Canonical display fields come from `v_resolved_cases` — healed where available, raw as fallback.

---

## Boolean Search: safety model

User input goes through a strict multi-stage pipeline before reaching Postgres:

```
1. Tokenize (regex; caps operators; strips noise)
2. Token count guard (≤ 256 tokens)
3. Operator placement validation (no leading AND, no trailing NOT, etc.)
4. Parenthesis balance check
5. Lexeme sanitization (only [A-Za-z0-9_] through each term)
6. Allowlist check on final tsquery string (no characters outside grammar)
7. to_tsquery('english', %s) via parameterized query
```

Invalid input raises `BooleanQueryError` and returns a `warnings[]` array to the caller — Postgres never sees malformed input.

---

## Self-healing services

| Service | What it does |
|---|---|
| `case_identity_resolver` | Resolves a case from case_uid, exact citation, alias, or title similarity |
| `case_enrichment_service` | Fetches cached LLM enrichments; returns `enrichment_missing` if ENABLE_LLM=false |
| `metadata_healer` | Creates staged correction candidates; never overwrites `legal_cases` directly |
| `alias_learning_service` | Stores new aliases and query→case mappings from search signals |
| `resolved_case_service` | Returns trusted display metadata via `v_resolved_cases` |

The healing layer never blindly overwrites production data. All suggestions land in `metadata_correction_candidates` with a `confidence` score and a `status` of `pending` or `auto_approved` (≥0.95 confidence with evidence only).

---

## RAG guardrails

```
No retrieved evidence → no legal answer.
```

Every `/rag/answer` response includes:

```json
{
  "answer": "...",
  "evidence": [...],
  "citations": [...],
  "unsupported_claims": [],
  "verification_status": "verified | weak | insufficient_evidence"
}
```

The answer generator is intentionally deterministic and evidence-only. LLM generation can be wired in behind `ENABLE_LLM=true` without changing the guardrail API or the response schema.

---

## Local-first, cloud-ready

### Local now (zero paid dependencies)

- PostgreSQL (psycopg2 connection pool)
- FastAPI + uvicorn
- Local file storage (`./storage`)
- FastAPI BackgroundTasks for jobs (no Redis, no Celery)
- Optional memory bridge (off by default)
- No paid LLM (`ENABLE_LLM=false`)
- No OCR (`ENABLE_OCR=false`)

### Cloud later (no API changes needed)

| Component | Local | Cloud replacement |
|---|---|---|
| Auth | `AUTH_DISABLED=true` | JWT / RBAC middleware |
| Job queue | BackgroundTasks | Celery + Redis / RQ / cloud queue |
| File storage | Local `./storage` | S3 / GCS / Azure Blob |
| LLM | Disabled | OpenAI / Anthropic / local model |
| OCR | Disabled | Tesseract / cloud OCR API |
| Observability | Logs only | OpenTelemetry / Datadog / Sentry |

---

## v5.0 → v5.1 hardening changes

Applied after a structured code review (original score: 7.6/10).

### Critical fixes

| Issue | Fix |
|---|---|
| SQL injection risk in Boolean executor | Strict multi-stage parser; allowlist validation on tsquery output before Postgres execution |
| `lru_cache` on stateful DB-write function | Replaced with explicit resettable module-level cache (`_cached_ctx`) with `threading.Lock` |
| Boolean CTE double-params bug | Separate `case_filter_params` and `para_filter_params` built independently per CTE |
| `treatment_analyzer.py` was an empty stub | Real deterministic treatment analysis reading `case_relationships` + `case_authority_scores` |
| `jobs/runner.py` fell through to noop for all jobs | `TASK_REGISTRY` dispatch dict; unsupported types return `rejected` status immediately |

### Security / correctness

| Issue | Fix |
|---|---|
| CORS `allow_credentials=True` with `*` origin | `cors_allow_credentials` property auto-disables credentials when origin is `*` |
| No upload size enforcement | `Content-Length` check + chunked-read rejection at `MAX_UPLOAD_MB` boundary |
| Citation match using `ILIKE '%value%'` | Exact `=` match first; length-guarded ILIKE fallback only for identifiers ≥ 8 chars |

### Quality

| Issue | Fix |
|---|---|
| `workspaces/models.py` missing | Created with typed `WorkspaceCreatePayload`, `WorkspacePatchPayload`, `WorkspaceSectionItemPayload` |
| Duplicate `documents/chunking.py` | Removed; `documents/chunker.py` is the single chunker |
| Arbitrary snippet limit `420` (magic number) | Named constant `DEFAULT_SNIPPET_LIMIT = 420` in `utils/text.py` |
| `admin/db/stats` ran `COUNT(*)` on all tables | Uses `pg_stat_user_tables` approximate counts by default; `?exact=true` opt-in |
| Session memory bridge blocked API response | Moved to FastAPI `BackgroundTask`; slow/offline memory backend no longer stalls the request |
| `SearchRequest` had no `max_length` guard | `max_length=2000` added to query fields in `models.py` |
| No tests | `tests/test_smoke.py` — startup, import, and route registration coverage |

---

## Remaining known gaps (next iteration)

These are intentional deferments, not oversights:

| Gap | Notes |
|---|---|
| `APIResponse` model defined but unused | Either wire it as `response_model` on all routes or remove it; currently dead code |
| No `response_model` on any route | FastAPI auto-serializes but loses schema docs and type safety on `/docs`; add incrementally |
| Proximity search uses Python-side word filter | Candidate pool capped at `max(limit*10, 100)`; acceptable for MVP, replace with `phraseto_tsquery` under load |
| `chat` endpoint is sync `def` | Route calls sync DB code through uvicorn thread pool; works correctly but should be annotated |
| Test coverage is still limited | Smoke tests plus Boolean parser and RAG guardrail tests exist; still add integration tests for search DB paths and workspace CRUD |
| No structured logging / request IDs | Add `structlog` or a request-ID middleware before production |

---

## Startup verification checklist

After applying schema v4 and running the backend:

```
GET  /health                     → { "status": "ok" }
GET  /admin/health/full          → { "db_ok": true, ... }
GET  /admin/db/stats             → all main tables exist with row counts
GET  /admin/search/status        → views and extensions present
GET  /admin/embeddings/status    → chunk counts (if embeddings generated)
GET  /admin/healing/stats        → alias / correction / mapping counts
POST /search/research            → results array with diagnostics
POST /boolean/search             → results with tsquery echoed back
GET  /precedent/{case_uid}/treatment  → risk_level + summary
POST /jobs  {"job_type":"noop"}  → job created and completed
```


## v5.1 → v5.2 precision polish

| Area | Change |
|---|---|
| Documentation | Replaced README and production report with the final structured versions: environment flags, search syntax, job types, verification states, local-to-cloud migration, and known limitations |
| Search performance | Added early exit for high-confidence alias/query-mapping hits and exact citation hits to avoid unnecessary fallback DB round-trips |
| RAG consistency | Standardized `verification_status` to `verified`, `weak`, or `insufficient_evidence` to match the API documentation |
| Tests | Added unit tests for Boolean parser safety and RAG guardrails; smoke tests now skip cleanly in environments missing runtime DB dependencies |
