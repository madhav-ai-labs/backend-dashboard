# Madhav.ai Backend

The FastAPI service behind Madhav.ai, a legal research and practice tool for Indian litigation. It
provides search over a corpus of about 42,000 judgments, AI case analysis, LLM drafting of
pleadings, matter workspaces and private documents, and the multi-tenant layer around them:
sign-in, authorization, plans and billing, provisioning, retention and support access.

It runs against PostgreSQL. The corpus schema ("schema-v4": `legal_cases`, `legal_paragraphs`,
`app_users`, `organizations`, the `workspace_*` tables) belongs to a separate ingestion project.
This service reads it, adds its own tables beside it, and never migrates it or writes `legal_cases`.

The frontend is a separate repository (`../Frontend`).

---

## Layout

```
Backend/
  main.py  config.py  db.py  models.py
  auth/           sign-in, sessions, two-factor, the request identity (a ContextVar)
  account/        profile, preferences, avatar, security, account export
  authz/          the authorization engine, contexts, roles, grants, walls, audit,
                  and the commercial axes: plans, entitlements, seats, lifecycle
  billing/        subscriptions, the Razorpay client and a fake provider, webhooks, reconciliation
  provisioning/   enterprise and self-serve provisioning runs, bulk administration, diagnostics
  support/        scoped, approved, time-limited support access
  retention/      retention states, purge, legal holds
  exports/        durable, expiring data exports
  sharing/        external sharing of a single resource, and the external viewer's API
  notifications/  the in-app feed and security notices
  orchestration/  the request manager, job queue, worker pools, quotas, SSE events
  llm/            the model adapter, priority scheduler, external-model governance
  search/         the multi-strategy corpus search
  boolean/        boolean search (see boolean/BOOLEAN_SEARCH.md)
  cases/          case viewer, paragraphs, citations, PDF, annotations
  research/       Research Mode: presets, archive, progressive loader
  rag/            evidence-grounded answers and their guardrails
  healing/        metadata corrections, review queue
  precedent/      treatment analysis and citation chains
  drafting/       templates, generation, refine, review, statutory validation, PDF export
                  (see drafting/DRAFTING_ENGINE_PRODUCTION_GUIDE.md)
  artifacts/      stored drafts, versions, exports
  documents/      private uploads, parsing, chunking
  workspaces/     matters, their sections, the practice worklist
  sessions/       research sessions and messages
  events/         calendar events
  traditional/    facet lists for filters
  admin/          health and corpus diagnostics
  schema/         SQL for the tables this service owns
  scripts/        operator scripts (backfills, provisioning CLI, drills)
  scratchpad/     the check suites and their fixtures
```

---

## Requirements

- Python 3.11 or newer
- PostgreSQL 14 or newer with schema-v4 applied and the corpus loaded
- Extensions `pg_trgm` and `unaccent`. `vector` (pgvector) is optional and only used for semantic
  retrieval.
- Ollama, if you want generation. Everything else works without it.

## Setup

The virtual environment lives inside this folder.

```powershell
cd Backend
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Edit `.env` and set the database connection at least. Then apply the SQL in `schema/`. Each file is
plain SQL written to be re-runnable (`CREATE TABLE IF NOT EXISTS`); there is no migration runner,
and no file records the order to apply them in.

## Run

The app imports as `Backend.main:app`, so start it from the folder **above** `Backend/`.

```powershell
cd ..
Backend\.venv\Scripts\python.exe -m uvicorn Backend.main:app --host 0.0.0.0 --port 8000
```

| URL | What it is |
|---|---|
| `http://localhost:8000/docs` | Interactive API explorer, every route |
| `http://localhost:8000/health` | Liveness |
| `http://localhost:8000/admin/health/full` | Database connectivity and feature flags |

Startup opens the connection pool, bootstraps the platform context and any
`PLATFORM_STAFF_EMAILS`, recovers orchestration state left by a previous process, and starts the
worker pools. A database that is down does not stop the app booting; `/admin/health/full` reports it.

## Checks

There is no `tests/` directory. The checks are standalone suites under `scratchpad/`, each of which
cleans up the rows it creates.

```powershell
# every suite, one after another (several minutes)
Backend\.venv\Scripts\python.exe -u Backend\scratchpad\run_battery.py

# only suites whose name starts with these words
Backend\.venv\Scripts\python.exe -u Backend\scratchpad\run_battery.py authz seats

# one suite
Backend\.venv\Scripts\python.exe -u Backend\scratchpad\entitlements_check.py
```

Most suites use FastAPI's `TestClient` and need only the database. Two need a running server and
fail with a connection error without one:

| Suite | Needs |
|---|---|
| `scratchpad/account_check.py <base-url>` | a server started with `AUTH_DISABLED=true` |
| `scratchpad/auth_check.py <base-url>` | a server started with `AUTH_DISABLED=false` |

If another backend is running against the same database, its workers claim jobs from the shared
queue and some orchestration suites fail on that contention.

`scripts/test_parse_inputs.py` checks query parsing and `scripts/research_check.py` checks Research
Mode retrieval. `boolean/tests/test_boolean.py` targets earlier parser modules, not the live
boolean endpoint.

---

## Configuration

Settings load from `Backend/.env` (`config.py`). `.env.example` lists every variable with its
default. The ones that change behaviour most:

| Variable | Default | Effect |
|---|---|---|
| `AUTH_DISABLED` | `true` | `true` skips sign-in and uses an auto-created dev user. `false` requires a session on every non-exempt route. |
| `ALLOW_REGISTRATION` | `true` | Whether `POST /auth/register` is open. |
| `PLATFORM_STAFF_EMAILS` | empty | Comma-separated Madhav.ai staff, bootstrapped into the platform context at startup. |
| `CORS_ORIGINS` | localhost `:3000` and `:5173` | Comma-separated, not JSON. `*` turns credentials off. |
| `ENABLE_LLM` | `true` | Gates every model call. |
| `OLLAMA_URL`, `OLLAMA_MODEL` | `http://localhost:11434`, `llama3.1:8b` | The local model. |
| `EXTERNAL_LLM_ENABLED` | `false` | Platform switch for external models. Even when on, nothing is sent without the organization's own authorization (`llm/governance.py`). |
| `MODEL_CONCURRENCY` | `1` | Generations that may run at once. |
| `ORCHESTRATION_ENFORCED` | `true` | `false` is the rollback path: routes run their work directly, with no job. |
| `ORCHESTRATION_WORKERS_ENABLED` | `true` | The FAST, AI and HEAVY pools. Off leaves detached jobs queued. |
| `HEAVY_DB_SLOTS` | `2` | Corpus searches that may run at once. |
| `HEAVY_STATEMENT_TIMEOUT_SECONDS` | `240` | Statement timeout for heavy work. |
| `RAZORPAY_ENABLED` | `false` | Off uses the built-in fake provider, which exercises the real webhook route. |
| `RAZORPAY_MODE` | `test` | Part of every provider key in the database, so test and live records cannot be confused. |
| `BILLING_GRACE_DAYS` | `7` | How long a past-due subscription keeps working before the workspace becomes read-only. |
| `HEALING_AUTO_APPLY` | `false` | Metadata corrections are review-only unless this is on. |
| `SMTP_HOST` | unset | Unset leaves outbound email queued in `outbound_messages`. |
| `ENABLE_EMBEDDINGS`, `ENABLE_OCR` | `false` | Optional embedding generation and OCR. |

`get_settings()` is cached, so changing a variable needs a full restart, not `--reload`.

The Razorpay key secret and webhook secret are server-side only. They are never returned by an
endpoint and must never be committed.

---

## How a request is handled

### Authentication

Password sign-in with opaque session tokens (not JWT), stored hashed, in an httpOnly cookie. TOTP
two-factor, backup codes and lockout are implemented. A raw-ASGI middleware resolves the cookie
into a request identity that services read from a ContextVar.

With `AUTH_DISABLED=false`, everything needs a session except sign-in, `/health`, `/docs`,
`/admin/health/full`, the external viewer under `/external/`, invitation previews under
`/invitations/`, and the billing webhook, which authenticates by HMAC instead.

The dev user that `AUTH_DISABLED=true` creates has no password. Run
`scripts/set_user_password.py` before switching authentication on, or you cannot sign in as it.

### Authorization

One engine (`authz/engine.py`) decides every access, and it denies by default.

A **context** is an `organizations` row: `individual` (a Personal workspace with exactly one
owner), `firm`, or `platform` (the system tenant for background work). The organization owns
everything in it.

For a member of a firm the decision runs in this order, and the first match wins: account and
context, organization lifecycle, plan feature, access mode, membership and seat, ethical wall,
explicit deny, classification against clearance, resource state, organization policy, explicit
grant, then assignment or role profile. A Personal workspace's owner is allowed everything in it,
subject to lifecycle, plan, access mode and resource state.

Two rules are easy to miss:

- **Administrative capabilities never grant content.** `member.manage` or `audit.view` lets
  someone administer; it does not let them open a matter.
- **Refusals are uniform.** A resource the caller cannot reach answers `404 not_found`, the same as
  one that does not exist. `403 permission_denied` is used only where the caller can already see
  the thing. The reason code goes to the audit log, never into the response.

Lists and counts use the same rules through `guard.scope(...)`, which returns a SQL predicate, so a
list never contains a row the caller could not open.

### Commercial layer

Seven states, each with one writer, composed in the engine and never derived from one another:

| State | Where | Writer |
|---|---|---|
| Billing | `billing_subscriptions.status`, `commercial_contracts.status` | `billing/service.py` |
| Entitlement | `org_entitlements` (features, allowances, limits) | `authz/entitlements.py` `apply()` |
| Access mode | `org_entitlements.access_mode`: `full`, `read_only`, `frozen` | `entitlements.apply()` |
| Organization lifecycle | `organizations.lifecycle_state` | `authz/lifecycle.py`, `provisioning/service.py` |
| Provisioning | `provisioning_runs`, `provisioning_steps` | `provisioning/service.py` |
| User and seat | `organization_members.status`, `.seat_status` | `authz/admin.py`, `authz/seats.py` |
| Retention and legal hold | `retention_states`, `legal_holds` | `retention/service.py`, `retention/holds.py` |

What follows from keeping them apart:

- A restricted workspace (`read_only` or `frozen`) refuses new work and keeps `view`, `download`
  and `export`. Nothing is deleted because of a billing, contract or entitlement change.
- A payment becomes access only when the signed webhook arrives. `POST
  /billing/subscriptions/{uid}/verify` checks a signature and reports state; it grants nothing.
- A legal hold blocks delete and purge and nothing else.
- Billing code reaches authorization only through `entitlements.apply()`.
  `scratchpad/migration_check.py` scans for violations.

Plans are a versioned catalogue (`authz/plans.py`, stored in `plan_catalogue` and
`plan_versions`). The amounts in it are placeholders, marked as such. A workspace with no
entitlement row resolves to the `legacy` plan: every feature, no limits.

### Orchestration

Every expensive operation (a corpus search, a model call, text extraction, PDF rendering) goes
through one function, `orchestration/request_manager.submit`. No route handler does that work
directly; `scratchpad/migration_check.py` scans for it.

`submit` authenticates, authorizes, validates, checks idempotency, resource feasibility and quota,
computes priority, applies admission control, snapshots input versions, and then writes the
request, workflow, jobs, outbox rows and audit event in one transaction.

- A job is durable. An HTTP response, blocking or streaming, is a view of it. Closing the
  connection does not stop the job.
- **The only way to stop a job is `POST /jobs/{job_uid}/cancel`.** A cancelled job commits nothing.
- Attached jobs start at once and answer on the same request. Detached workflows answer `202` with
  links, and the worker pools run them.
- Send an `Idempotency-Key` header and a retry returns the original job.
- Priority is computed on the server. Clients cannot set it.
- A refusal carries a `code` and, where waiting helps, a `Retry-After` header.

`GET /orchestration/operations` lists every registered operation.

---

## API reference

`/docs` is the complete list. The tables below cover the product surface; the administrative
routers are summarised after them.

### Search

| Route | Purpose |
|---|---|
| `POST /search` | Normal or research search, by `mode` |
| `POST /search/normal` | Normal search |
| `POST /search/research` | Research search, always including paragraph text |
| `POST /search/normal/stream`, `POST /search/research/stream` | The same search as a streamed job |
| `GET /search/suggest?q=` | Title, citation and alias suggestions |
| `POST /boolean/search`, `POST /boolean/search/stream` | Boolean search |
| `POST /chat` | Compatibility endpoint that maps `mode` and `query` onto search |

Search accepts filters as a `filters` object or inline in the query string:

| Syntax | Example |
|---|---|
| Exact phrase | `"natural justice"` |
| Proximity, either order | `delay NEAR/5 fir`, `delay W/5 fir` |
| Proximity, in order | `"natural justice" PRE/10 hearing` |
| Field | `court:Supreme`, `year:2021`, `from:2015 to:2022`, `act:IPC`, `section:302`, `article:21`, `judge:...`, `party:State`, `petitioner:...`, `respondent:...`, `citation:"AIR 2020 SC 100"` |
| Exclusion | `NOT dismissed`, `-delay` |

That inline syntax belongs to `/search`. Boolean search has its own, smaller grammar: see
`boolean/BOOLEAN_SEARCH.md`.

`filters` accepts `court`, `court_code`, `court_level`, `year`, `year_from`, `year_to`, `act(s)`,
`section(s)`, `article(s)`, `judge(s)`, `subject(s)`, `party`, `petitioner`, `respondent`,
`citation`, `case_uid` and `negative_terms`. Anything else is dropped without an error.

A streamed search sends a `stage` frame per strategy, carrying the `job_id`. It sends **no `done`
frame and no results**: when the stream closes, read the result from `GET /jobs/{job_uid}`.

### Cases and filters

| Route | Purpose |
|---|---|
| `GET /cases`, `GET /cases/{case_uid}` | List and detail |
| `GET /cases/{case_uid}/viewer` | Viewer payload, healed metadata where available |
| `GET /cases/{case_uid}/paragraphs` | Extracted text |
| `GET /cases/{case_uid}/citations`, `/relationships`, `/authority` | Citation data |
| `GET /cases/{case_uid}/pdf` | The original file, where one is reachable |
| `GET`, `POST /cases/{case_uid}/annotations`, `DELETE .../{annotation_id}` | The caller's marks |
| `GET /traditional/courts`, `/years`, `/acts`, `/sections` | Facet lists with counts |
| `GET /precedent/{case_uid}`, `/chain`, `/treatment` | Precedent profile, citation chain, treatment |

### Research Mode

| Route | Purpose |
|---|---|
| `GET /research/presets` | The nine analyses: `key-points`, `judgements`, `quick-brief`, `legal-test`, `arguments`, `weakness`, `strategy`, `fact-vs-law`, `citations` |
| `POST /research/cases/{case_uid}/open` | Queue the presets that are missing, in tiers. Idempotent. |
| `POST /research/cases/{case_uid}/presets/{preset_id}/request` | Promote, attach to, or create the job for one preset |
| `GET /research/status?case_uid=` | Preset states, for polling |
| `GET /research/archive/{case_uid}` and `/{preset_id}`, `/versions`, `/versions/{n}` | Archived analyses and their history |
| `POST /research/refresh` | Regenerate stale analyses |
| `POST /research` | One analysis, blocking |
| `POST /rag/answer`, `POST /rag/answer/stream` | An evidence-grounded answer |
| `GET /rag/citation` | Resolve one citation |
| `GET /healing/...`, `POST /healing/...` | Metadata health for a case, the correction review queue |

Every answer carries `evidence[]`, `citations[]`, `unsupported_claims[]` and a
`verification_status` of `verified`, `weak` or `insufficient_evidence`. No retrieved evidence
means no answer.

### Workspaces, documents and drafts

| Route | Purpose |
|---|---|
| `POST`, `GET /workspaces` | Create and list matters. `?count_only=true`, `?include=document_count` |
| `GET`, `PATCH`, `DELETE /workspaces/{matter_uid}` | One matter |
| `GET /workspaces/{matter_uid}/detail`, `/sections` | The matter's content |
| `POST`, `PUT /workspaces/{matter_uid}/sections/{section}` | Append to or replace a section |
| `PUT`, `DELETE /workspaces/{matter_uid}/sections/{section}/items/{item_id}` | One item, merged under a lock |
| `GET /workspaces/tasks`, `/notes` | Tasks and notes across matters |
| `GET /workspaces/practice/{section}`, `PUT`, `DELETE .../items/{item_id}` | Tasks and notes that belong to no matter |
| `POST /documents/upload`, `GET /documents`, `GET`, `PATCH /documents/{uid}`, `/chunks`, `/file` | Private documents |
| `POST`, `GET /artifacts`, `GET`, `PATCH /artifacts/{uid}` | Stored drafts |
| `GET /artifacts/{uid}/export/{fmt}`, `/versions`, `/collaborators`, `POST .../revert` | Export, history, revert |
| `/drafting/...` | Generation, refine, review, analysis, PDF export: see the drafting guide |
| `/sessions`, `/sessions/{uid}/messages`, `/branch` | Research sessions. Filter with `?session_type=` |
| `/events` | Calendar events |

List endpoints cap at `limit=100` and return rows. For a number, use `?count_only=true`, which
`/documents`, `/artifacts`, `/sessions`, `/workspaces`, `/events` and `/notifications` support.

### Jobs

| Route | Purpose |
|---|---|
| `GET /jobs`, `GET /jobs/active`, `GET /jobs/{job_uid}` | The caller's jobs |
| `GET /jobs/{job_uid}/events` | Reattach to a job's stream. Send `Last-Event-ID` to resume. |
| `POST /jobs/{job_uid}/cancel` | Stop a job |
| `GET /workflows/{uid}`, `/events`, `POST .../cancel` | Multi-job workflows |
| `GET /requests/{request_uid}` | The original request |
| `GET /orchestration/health`, `/metrics`, `/quotas`, `/dlq`, `/operations`, `/audit/verify` | Operator views |
| `POST /orchestration/dlq/{job_uid}/replay`, `POST /orchestration/health/probe` | Operator actions |

### Administrative routers

| Prefix | Covers |
|---|---|
| `/auth` | Register, sign in, second factor, sign out, current session |
| `/account` | Profile, preferences, avatar, password, two-factor, sessions, account export, closure |
| `/notifications` | The feed, mark read |
| `/contexts`, `/authz` | The caller's workspaces, switching, capabilities, "my work" |
| `/organizations`, `/org/...`, `/matters/{uid}/participants`, `/invitations/{token}` | Members, invitations, roles, teams, grants, ethical walls, policy, audit, access review, seats, entitlement, lifecycle, ownership transfer, offboarding, bulk operations |
| `/org/retention`, `/org/legal-holds` | Retention states, purge, legal holds |
| `/exports` | Create, list, download exports |
| `/shares`, `/external` | External shares, and the recipient's viewer |
| `/billing` | Plans, subscription state, checkout, cancel, seats, enterprise enquiries, the webhook |
| `/platform/...` | Madhav.ai staff only: contracts, plan versions, provisioning runs, organization diagnostics, share settings, support grants |
| `/admin` | Health, corpus and embedding statistics |

---

## Search pipeline

A research search is a sequence of independent strategies. These are its phases, in order, and the
names a streamed search reports:

```
alias_lookup  citation  fuzzy_title  party  metadata  paragraph
exact_phrase  proximity  fallback  ranking
```

Every search response carries `diagnostics.phase_ms`, the time spent in each. Each phase boundary
is also a cancellation point, so a Stop takes effect at the next one.

Boolean search has three phases (`parse`, `searching`, `snippets`) because it is one SQL statement.
A Stop cannot interrupt that statement.

---

## Database

Tables this service reads but does not own, from schema-v4: `legal_cases`, `legal_paragraphs`,
`legal_semantic_chunks`, `legal_citations`, `case_relationships`, `case_authority_scores`, the
healing tables and views (`case_aliases`, `query_case_mappings`, `metadata_correction_candidates`,
`v_resolved_cases`, `v_case_search_aliases`), `app_users`, `organizations`,
`organization_members`, and the `workspace_*` tables.

Tables this service owns are defined in `schema/`:

| File | Tables |
|---|---|
| `account_and_auth.sql` | Credentials, sessions, profiles, preferences |
| `notifications.sql` | The notification feed |
| `authorization.sql` | Profiles, roles, teams, assignments, grants, ethical walls, policies, invitations, external sharing, outbound messages |
| `commercial.sql` | Plan catalogue, entitlements, subscriptions, payments, contracts, provisioning runs |
| `support_access.sql` | Support grants and their access log |
| `retention.sql` | Retention states, legal holds, purge tombstones |
| `exports.sql` | Export jobs |
| `request_orchestration.sql` | Requests, workflows, jobs, events, outbox, quotas, AI provenance, audit events |
| `research_archive_and_healing.sql`, `research_loader.sql` | Archived analyses, source versions, loader events |
| `workspace_events_and_annotations.sql`, `workspace_practice_items.sql` | Calendar events, case annotations, the practice worklist |
| `pgvector_semantic_chunks.sql` | The optional vector column |

The pool is a `psycopg2` `ThreadedConnectionPool`. Checkouts wait for a free connection rather than
failing, and heavy work runs under a statement timeout.

---

## Scripts

| Script | Purpose |
|---|---|
| `scripts/set_user_password.py` | Set an account's password from the command line |
| `scripts/provision.py` | Provision customers through the same service the platform console uses |
| `scripts/commercial_backfill.py` | Put existing workspaces on a plan. Dry run unless `--apply`. |
| `scripts/authz_backfill.py` | Bring existing data under the authorization model. Dry run unless `--apply`. |
| `scripts/healing_backlog.py` | Queue, inspect and requeue the metadata-healing backlog |
| `scripts/migrate_artifact_content_html.py` | Convert stored drafts to canonical HTML. Dry run unless `--apply`. |
| `scripts/backfill_notifications.py` | Seed the notification feed from existing activity |
| `scripts/backfill_chunk_vectors.py` | Copy stored embeddings into a pgvector column |
| `scripts/orchestration_drill.py` | Recovery drill for request orchestration |
| `scripts/check_duplicates.py` | Report duplicate or inconsistent case metadata |
| `scripts/research_check.py`, `scripts/test_parse_inputs.py` | Checks, see above |

---

## Not built

- **Integrations and service credentials.** The `integrations` and `api_access` allowances exist as
  names. There is no connection or credential table and no provider.
- **Enterprise data import.** Provisioning records that an import was requested and imports nothing.
- **Court-specific format profiles and a filing specification** for drafts. There is one generic
  format profile, and it reports low confidence.
- **Interrupting SQL in flight.** A Stop lands at the next phase boundary; the statement timeout
  bounds a runaway query.
- **Treating a dropped connection as a cancel.** A view may disconnect while its job commits.
- **PostgreSQL row-level security.** Isolation is enforced in the application and by triggers.

## Recorded but not enforced

- Plan allowances `corpus_search`, `boolean_search`, `rag_corpus` and `research_presets` are stored
  on every entitlement, and nothing checks them. Only `data_export` and `bulk_admin` are enforced.
- Plan limits `storage_gb`, `ai_runs_per_day`, `casespaces` and `external_shares` are stored and
  not enforced. `seats` and `exports_per_month` are.

## Known characteristics

- **The paragraph-text scan dominates research search.** Measured in October 2026 at about 40 of
  40.5 seconds; every other phase together was under half a second.
- **`POST /search/normal` also pays it.** The route sets `include_paragraphs = False` only when the
  field is `None`, and `SearchRequest.include_paragraphs` is declared `bool = True`, so that branch
  never runs. Making it live would cut normal search to well under a second and change which
  results it returns. That is an open product decision, not a bug to fix quietly.
- **Boolean search over the whole corpus was measured at about 116 seconds** for a broad query.
- **The `judge` and `subject` filters match nothing in the current corpus.** `legal_cases.subjects`
  is empty and `legal_cases.judges` holds stringified records rather than names. The fix belongs in
  the ingestion project.
- `local_pdf_path` points at the ingestion machine. `GET /cases/{uid}/pdf` is GET-only (ranged GET
  works, HEAD is 405), so probe the route instead of trusting the column.
- `GET /cases/{uid}/viewer` omits `case_uid` from its payload.
- Many cases have no `case_title`. Fall back to petitioner v. respondent, then case number, then
  citation.
- FastAPI drops unknown query parameters silently. `GET /sessions?mode=research` filters nothing;
  the parameter is `session_type`.

---

## Other documents

- `boolean/BOOLEAN_SEARCH.md` — the boolean endpoint's grammar and behaviour
- `drafting/DRAFTING_ENGINE_PRODUCTION_GUIDE.md` — templates, generation, validation, export
- `../Madhav_ai_Final_Architecture_Gap_Specification_FINAL_v2.md` — the collaboration, enterprise
  and authorization spec; its §57 maps each requirement to the code
