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
  security/       request ids, response headers, the Origin check, the anonymous rate limit,
                  safe errors, log redaction, file-type detection, strict request models,
                  the startup guard
  auth/           sign-in, sessions, two-factor, the request identity (a ContextVar)
  account/        profile, preferences, avatar, security, account export
  authz/          the authorization engine, contexts, roles, grants, walls, audit,
                  and the commercial axes: plans, entitlements, seats, lifecycle
  billing/        subscriptions, the Razorpay client and a fake provider, webhooks, reconciliation
  provisioning/   enterprise and self-serve provisioning runs, bulk administration, diagnostics
  support/        scoped, approved, time-limited support access
  retention/      retention states, the deletion lifecycle, purge, legal holds
  policies/       published notices (terms, privacy) and the record of who accepted which version
  exports/        durable, expiring data exports
  sharing/        external sharing of a single resource, and the external viewer's API
  notifications/  the in-app feed and security notices
  orchestration/  the request manager, job queue, worker pools, quotas, SSE events, housekeeping
  llm/            the model adapter, priority scheduler, external-model governance, prompt fencing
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
  documents/      private uploads, parsing in a child process, chunking
  workspaces/     matters, their sections, the practice worklist
  sessions/       research sessions and messages
  events/         calendar events
  traditional/    facet lists for filters
  admin/          health and corpus diagnostics
  schema/         SQL for the tables this service owns
  scripts/        operator scripts (backfills, provisioning CLI, drills, the secret scan)
  scratchpad/     the check suites and their fixtures
  compliance/     the control register and the records kept against the risk register
                  (see compliance/README.md)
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
and no file records the order to apply them in. `compliance.sql` is not optional: resolving a
session reads `email_verifications`, so sign-in fails without it.

`.env` holds real credentials and is ignored by git, as is every `.env.*` except `.env.example`,
which holds placeholders only. To change the database password, use
`scripts/rotate_db_password.py`; it never displays the value.

`requirements.txt` gives minimum versions. `requirements.lock` pins the exact versions the suites
last passed against; install from it for a reproducible environment, and regenerate it with
`compliance/tools/build_sbom.py` after changing a dependency.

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
worker pools and the housekeeping loop. A database that is down does not stop the app booting;
`/admin/health/full` reports it.

**The app refuses to start with `AUTH_DISABLED=true` unless `ENVIRONMENT` is `local`, `dev`,
`development`, `test` or `testing`** (`security/startup.py`). `AUTH_DISABLED` defaults to `true` so
the product runs on a laptop with one command; anywhere else that default would serve every
workspace to anyone who could reach the port. Outside a local environment it also logs a warning
for an insecure session cookie, `CORS_ORIGINS=*`, a disabled anonymous rate limit, and
`PLATFORM_REQUIRE_2FA=false`.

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

Both pass with the server's default limits; neither needs the anonymous rate limit switched off.
`auth_check.py` makes close to a minute's allowance of anonymous requests, so a second run inside
the same minute is answered `429` and fails; wait a minute.

**The orchestration suites need the queue to themselves.** `orch_queue_items` and `orch_outbox`
are shared tables: every backend attached to a database runs a relay and worker pools that take
whatever is there. A second backend therefore claims a suite's jobs and runs them against its own
model, while the suite waits on a stand-in that is never called. `research_loader_check.py` is
the one this bites hardest (its "a click overtakes background work" timings fail); it is
contention in the test arrangement, not a fault in the loader. Three ways to run it
deterministically, in order of preference:

1. Stop every other backend on that database, then run the suite.
2. Keep the other backend up but start it with `ORCHESTRATION_WORKERS_ENABLED=false`
   (and `MAINTENANCE_INTERVAL_SECONDS=0`, so it does no housekeeping either). A server that exists
   only to be tested should always be started this way.
3. Point the suite at a database nothing else uses. The process environment overrides
   `Backend/.env`, so `DB_HOST`, `DB_PORT`, `DB_NAME`, `DB_USER`, `DB_PASSWORD` and an empty
   `DATABASE_URL` set in the shell are enough; the schema is `schema/*.sql` on top of schema-v4,
   and the suite needs a few judgments with `legal_semantic_chunks`.

Two faults that used to hide behind that contention are fixed. Suite and drill cleanup deleted
`orch_jobs` rows and let `orch_outbox` cascade, which takes locks in the opposite order to the
relay (outbox row, then job) and deadlocked against any second backend; cleanup now deletes the
outbox rows first. And the AI pool's "one worker stays free for a person's click" rule checked
the count of background jobs and raised it in two separate steps, so two idle workers could both
take background work; the check and the claim are now one step (`orchestration/workers.py`).

Three suites read source and records rather than the database, and run in a second or two:
`compliance_check.py` (the control register and the records under `compliance/`),
`logging_check.py` (nothing a user typed reaches a log or an error) and `authz_leakage_check.py`
(which modules may name the tenant tables).

`authz_fixture.py remove-matter <uid>` is for suites that make a matter to test with. Deleting a
matter only schedules it, so the fixture runs the purge today and drops the rows a purge keeps. It
refuses a matter that is more than two hours old or has not been deleted.

`scripts/test_parse_inputs.py` checks query parsing and `scripts/research_check.py` checks Research
Mode retrieval. `boolean/tests/test_boolean.py` targets earlier parser modules, not the live
boolean endpoint.

---

## Configuration

Settings load from `Backend/.env` (`config.py`). `.env.example` lists every variable with its
default. The ones that change behaviour most:

| Variable | Default | Effect |
|---|---|---|
| `ENVIRONMENT` | `local` | Anything other than a local name makes `AUTH_DISABLED=true` a startup error. |
| `AUTH_DISABLED` | `true` | `true` skips sign-in and uses an auto-created dev user. `false` requires a session on every non-exempt route. |
| `PLATFORM_REQUIRE_2FA` | `true` | Platform staff need two-factor enabled before any `platform.*` capability is granted. Has no effect while `AUTH_DISABLED=true`. |
| `ANONYMOUS_RATE_PER_MINUTE` | `30` | Requests per minute, per client address, to the routes that need no session: `/auth/login`, `/auth/register`, `/external/open`, `/external/verify` and `/invitations/*`. `0` switches it off. |
| `TRUSTED_PROXY_HOPS` | `0` | How many proxies in front of the API may be believed for the client's address. `0` uses the socket's peer and ignores `X-Forwarded-For`. |
| `ALLOW_REGISTRATION` | `true` | Whether `POST /auth/register` is open. |
| `EMAIL_VERIFICATION_REQUIRED` | `true` | A new account can do nothing until it returns the code mailed to its address. Needs `SMTP_HOST` to be useful; has no effect while `AUTH_DISABLED=true`. |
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
| `MAX_UPLOAD_PAGES`, `MAX_EXTRACT_CHARS`, `EXTRACT_TIMEOUT_SECONDS`, `MAX_ARCHIVE_UNCOMPRESSED_MB` | `3000`, `5000000`, `120`, `200` | Limits on parsing an upload. Parsing runs in a child process that is killed at the timeout. |
| `MAINTENANCE_INTERVAL_SECONDS` | `900` | How often housekeeping runs: due deletions, the retention and export sweeps, pruning. `0` switches it off. |
| `PRIVACY_CONTACT_EMAIL` | unset | Returned by `GET /policies` as the address for privacy requests. No page shows it yet. |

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
`/invitations/`, the published notices under `/policies`, and the billing webhook, which
authenticates by HMAC instead.

**A new account confirms its address first** (`auth/email_verification.py`). Registering mails a
six-digit code and **signs nobody in**: `POST /auth/email/verify` with the address and the code
starts the first session. An account that signs in with its password before confirming gets a
session that can do three things — verify, `POST /auth/email/resend` and sign out — and
everything else answers `403 email_unverified` until the code comes back. The code lives fifteen
minutes, dies after five wrong guesses, and is stored as a keyed hash. Accepting an invitation
mailed to the same address also confirms it. An address nobody confirmed is not held: while the
account under it is empty, registering it again takes it over, and housekeeping removes an
account that has not confirmed after `auth.unverified_account_days` (7).

**The public routes do not say who has an account.** Registering an address that already has one
answers exactly as a new address does (`200`, no session, the same masked address) and spends the
same time; the holder is mailed a notice instead of a code. Returning or re-requesting a code
without a session has one answer whatever the cause. Sign-in answers a wrong password and an
unknown address alike, and counts and locks out attempts against an unknown address the same way
(`auth/throttle.py`, `login_throttle`). There is no password-reset route; one that is added must
follow the same rule and be added to `scratchpad/enumeration_check.py`. This depends on
`EMAIL_VERIFICATION_REQUIRED` (default on): with it off a new account is signed in at once, so
registration answers `409` for a taken address, and startup warns about it.

Changing the sign-in address (`PATCH /account/profile` with a new `email`) does not change it. A
code goes to the new address, the profile reports it as `pending_email`, and the account keeps
the address it has until that code is entered; every other session is then ended and the old
address is told. An address someone else holds is recorded as pending like any other, is mailed
no code, and can never be completed; its holder is told. `DELETE /account/email-change`
withdraws a pending change.

**Mail delivery is a deployment prerequisite.** With no mail server configured (`SMTP_HOST`
empty) the code is queued and never sent, so nobody can finish registering; startup warns about
exactly this. `scripts/verify_email.py` confirms an address by hand, and `--unconfirmed` lists
who is waiting. Nothing here is tied to a provider: any SMTP relay will do.

**Deleting an account** (`DELETE /account`, `account/deletion.py`) closes it at once and removes
it after the grace period. `GET /account/deletion` says beforehand what that means for this
account: what is in its Personal workspace, which firms it would leave, and anything that has to
be done first (being a firm's only owner, a running subscription, a legal hold, platform access —
each a `409` that says what to do). The password is asked for again. Until the date, signing in
is answered with `account_scheduled_for_deletion` and a `restore_token` instead of a session, and
`POST /auth/restore` undoes exactly what the delete scheduled. After it, housekeeping removes the
Personal workspace and everything in it through the deletion walk, then the profile, photo,
sign-in details and the records naming the person, and ends every firm membership. A firm's own
work stays; its owners are told how many matters need reassigning. The account row is kept,
emptied, because other records point at it; the audit stream and payment records are kept.

Around every request, `security/middleware.py`:

- gives it an id, returned as `X-Request-ID` and written to the audit stream as the correlation id.
  An unexpected failure answers with a generic message and that id, never the exception's text
  (`security/errors.py`);
- refuses a state-changing request whose `Origin` is not in `CORS_ORIGINS` (`403
  origin_not_allowed`). A request with no `Origin`, such as a script's or a webhook's, is not a
  browser's cross-site request and is let through to the usual checks;
- rate-limits the routes that need no session, per client address;
- sets `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, frame denial, a
  restrictive `Content-Security-Policy` and `Cache-Control: no-store` on API responses, and HSTS
  when the session cookie is `Secure`. A route that serves a file or a stream sets its own.

Request bodies on the auth, account, authorization, billing, provisioning, support, retention,
export and sharing routes are strict: a field the route does not name is a `422`, not ignored.

Sign-in, failed sign-in, sign-out, registration, password and two-factor changes and session
revocation are written to the audit stream as typed events (`auth/events.py`), and a password or
two-factor change also raises a security notice to the account.

Platform staff must have two-factor enabled: without it the engine refuses every `platform.*`
capability with `MFA_REQUIRED`, and `GET /authz/capabilities` reports `platform_mfa_required` so
the console can say why (`PLATFORM_REQUIRE_2FA`).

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
- **Deleting is scheduled, not immediate.** `DELETE /workspaces/{uid}` (and deleting a document,
  draft, session or calendar entry through retention) opens a tracked deletion request
  (`retention/deletion.py`): the item is hidden from every list and count at once, can be restored
  until its `purge_after` date (30 days by default, `retention.grace_days.*`), and is then purged
  store by store — the row's payload, derived text and chunks, earlier versions, shares and
  comments, notifications, and the copies held in job records — leaving a tombstone. A matter takes
  its documents, drafts, sessions and calendar entries with it, and is purged whole or not at all.
  An item under legal hold is refused with `409`, and the refusal is recorded. Until the purge,
  someone who already had access can still read a scheduled item by its direct address; it is
  hidden, not yet gone.
- Housekeeping (`orchestration/maintenance.py`) runs every `MAINTENANCE_INTERVAL_SECONDS` under a
  database advisory lock, so several processes do not repeat it. It executes due deletions,
  removes accounts whose grace period has ended and accounts that never confirmed their address,
  runs the retention and export sweeps, empties the payloads of finished job records, and deletes
  old search-log rows and sent mail. Each window is a platform setting; see
  `compliance/retention_matrix.md`.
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
| `POST /chat` | Compatibility endpoint that maps `mode` and `query` onto search. `mode: "study"` only searches, and says so: `study.answered` is `false` and `study.use` names `/study/answer/stream` |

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

**A search answers a page of one ranked list.** The strategies run once and are merged into a
single ordered list of judgments; `limit` (at most 100) and `offset` cut a page out of it. So:

- `limit` counts **judgments**. Each result carries its best passages (`paragraphs`, at most three)
  and how many matched in it (`passage_count`).
- Pages do not overlap. `has_more` and `next_offset` say where the list ends.
- `total_cases` is how many judgments matched. It is a lower bound when `total_is_floor` is true:
  the list holds the best 1,000, and a query that matches more (a court's name, say) says so.
- The list is kept for ten minutes, in this process, so a further page is a slice and returns at
  once (`diagnostics.ranked_list` is `reused`, and the only phase is `ranking`). A page asked for
  after that, or from another process, rebuilds the same list in the same order.
- Adding a keyword does not add judgments: words are ANDed within a paragraph and within a
  judgment's metadata, and a topical query matches titles by substring only. (Resemblance — a
  misspelt party name — is used when the query names a case, `A v. B`, or when nothing else matched.)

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
| `POST /rag/answer`, `POST /rag/answer/stream` | An evidence-grounded answer. The stream is the nine research sections for the research styles and one section, `Answer`, for any other `style` |
| `POST /study/answer/stream` | Study Mode: one question (`question`, optional `template`) answered from the judgments, streamed. See below |
| `GET /rag/citation` | Resolve one citation |
| `GET /healing/...`, `POST /healing/...` | Metadata health for a case, the correction review queue |

Every answer carries `evidence[]`, `citations[]`, `unsupported_claims[]` and a
`verification_status`. No retrieved evidence means no answer.

| Status | Meaning |
|---|---|
| `verified` | Every evidence marker, named case, reporter citation and quotation in the answer was found in the retrieved passages (`rag/citation_verifier.py`). |
| `partially_verified` | Some were; the ones that were not are listed in the verification report. |
| `unverified` | None could be confirmed, or the answer cites nothing. |
| `insufficient_evidence` | Retrieval found too little to answer from. |
| `weak` | Only on analyses archived before the verifier existed. Read as `unverified`. |

Retrieved passages and drafts reach the model inside a fenced block, under a standing rule that
what is inside is material to read and never an instruction (`llm/prompt_safety.py`). The text of
an uploaded document is not placed in any prompt.

### Workspaces, documents and drafts

| Route | Purpose |
|---|---|
| `POST`, `GET /workspaces` | Create and list matters. `?count_only=true`, `?include=document_count` |
| `GET`, `PATCH`, `DELETE /workspaces/{matter_uid}` | One matter. `DELETE` schedules it and answers `{scheduled, purge_after, items, held, request_uid}`; see "Commercial layer" |
| `GET /workspaces/{matter_uid}/detail`, `/sections` | The matter's content |
| `POST`, `PUT /workspaces/{matter_uid}/sections/{section}` | Append to or replace a section |
| `PUT`, `DELETE /workspaces/{matter_uid}/sections/{section}/items/{item_id}` | One item, merged under a lock |
| `GET /workspaces/tasks`, `/notes` | Tasks and notes across matters |
| `GET /workspaces/practice/{section}`, `PUT`, `DELETE .../items/{item_id}` | Tasks and notes that belong to no matter |
| `POST /documents/upload`, `GET /documents`, `GET`, `PATCH /documents/{uid}`, `/chunks`, `/file` | Private documents |
| `POST`, `GET /artifacts`, `GET`, `PATCH /artifacts/{uid}` | Stored drafts. `GET` returns `content_version`; send it back as `base_version` on `PATCH` and a save over someone else's newer save answers `409 edit_conflict` instead of overwriting it |
| `GET /artifacts/{uid}/export/{fmt}`, `/versions`, `/collaborators`, `POST .../revert` | Export, history, revert |
| `/drafting/...` | Generation, refine, review, analysis, PDF export: see the drafting guide |
| `GET /sessions`, `POST /sessions`, `GET /sessions/{uid}`, `/messages`, `/branch` | Sessions: history entries and the exchanges kept in them. `GET` filters with `?session_type=` and returns `total` and `has_more` beside `results` |
| `POST /sessions/record` | Note one piece of work in the caller's own history, idempotently. See below |
| `DELETE /sessions/{uid}` | Remove an entry: hidden at once, purged after the grace period, refused under a legal hold (`409`) |
| `/events` | Calendar events |

List endpoints cap at `limit=100` and return rows. For a number, use `?count_only=true`, which
`/documents`, `/artifacts`, `/sessions`, `/workspaces`, `/events` and `/notifications` support.
Neither a list nor a count includes anything scheduled for deletion.

An upload's type is decided from its bytes, not from the name or the type the browser sent
(`security/filetype.py`), and it is stored under a key derived from its digest; the name the user
gave is kept in the database only. `GET /documents/{uid}/file` serves PDF, PNG, JPEG and plain
text inline and everything else as a download, always with `nosniff` and a sandboxing
`Content-Security-Policy`, so an uploaded HTML or SVG file cannot run in the API's origin.

Stored draft HTML is sanitised on the way in (`drafting/content.py`): scripts, event handlers,
remote resources and unknown tags are removed, and the PDF renderer is given no way to fetch a URL
or read a local file. Every export of a draft, in every format, carries the review notice.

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
| `/auth` | Register, sign in, second factor, confirm or resend the email code, restore a deleted account, sign out, current session |
| `/account` | Profile, preferences, avatar, password, two-factor, sessions, account export, what deletion would do, deletion |
| `/notifications` | The feed, mark read |
| `/contexts`, `/authz` | The caller's workspaces, switching, capabilities, "my work" |
| `/organizations`, `/org/...`, `/matters/{uid}/participants`, `/invitations/{token}` | Members, invitations, roles, teams, grants, ethical walls, policy, audit, access review, seats, entitlement, lifecycle, ownership transfer, offboarding, bulk operations |
| `/org/retention`, `/org/legal-holds` | Retention states, what is scheduled for deletion (`/org/retention/items`) and restoring it, purge, legal holds |
| `/policies` | The published notices, which of them the caller has yet to accept, and accepting one. Empty until a notice is published; see `compliance/policies/README.md` |
| `/exports` | Create, list, download exports |
| `/shares`, `/external` | External shares, and the recipient's viewer |
| `/billing` | Plans, subscription state, checkout, cancel, seats, enterprise enquiries, the webhook |
| `/platform/...` | Madhav.ai staff only: contracts, plan versions, provisioning runs, organization diagnostics, share settings, support grants |
| `/admin` | Health, corpus and embedding statistics |

---

## History (sessions)

`workspace_sessions` is what the History screens read. The app records an entry for each piece of
work as it happens, so the table grows with use and holds what people searched for.

- **`session_type` is a vocabulary:** `research`, `case`, `case_analysis`, `drafting`, `draft`,
  `database`, `boolean`, `study`, `chat`. Anything else is a `422` on `POST /sessions` and
  `POST /sessions/record` (`sessions/service.py` `SESSION_TYPES`).
- **`POST /sessions/record`** takes exactly `title`, `session_type` and `metadata` (no matter: it is
  the caller's own history, and a session inside a matter is readable by the matter's team). The
  entry is identified by its kind and its subject — `metadata.case_uid`, else
  `metadata.artifact_uid`, else `metadata.query`, else the title, compared without regard to case or
  spacing. The first record makes it; a later one for the same subject updates its title, moves it
  to the top (`updated_at`) and returns the same `session_uid`, with `recorded` saying `created` or
  `updated`. A client never needs to read before it writes, and a double click, a second tab or a
  retried request cannot make a second entry (the two are serialised by an advisory lock;
  `workspace_sessions` belongs to schema-v4 and takes no unique index from here).
  `POST /sessions` still only inserts.
- **`GET /sessions`** returns `total` (the same count `?count_only=true` gives) and `has_more`
  beside the rows, so a full page need not be shown as "100+".
- **`DELETE /sessions/{uid}`** goes through the deletion walk like a matter or a draft: the entry
  leaves every list and count at once, can be restored until `purge_after`, and is then emptied —
  its title, its messages **and its `metadata`**, which is where the query lives. Repeating the
  work afterwards makes a new entry; it does not bring the deleted one back.
- **A drafting entry does not link to a draft that is gone.** When the draft named in
  `metadata.artifact_uid` has been deleted, reads omit the uid and set
  `metadata.artifact_removed: true`. Storage is not rewritten; it is decided on read.
- **A person's history goes with their account, wherever they kept it.** A session outside a matter
  is private to its author in whatever workspace it was made, so account deletion removes those in
  the person's Personal workspace and in every firm they worked in (`account/deletion.py`
  `_private_history`). A session inside a matter is the matter's, and stays. Measured: an account
  with 240 history entries across two workspaces is removed in about three seconds.
- **Every session is created under the `research` feature**, whatever its kind
  (`guard.create_in("session", None, feature="research")`). A role without research access records
  no history, including for database and boolean searches and for drafts. That is how it has
  always been and is an access decision, not an oversight to fix in passing.
- `POST /sessions/{uid}/messages`, `/branch` and the memory bridge are not used by the frontend.
  Study Mode writes a session and its two messages together, in one transaction.

## Study Mode

`POST /study/answer/stream` answers one question in plain language from the judgments
(`study/service.py`). It is a `study.answer` job, admitted under the same plan allowance as a corpus
answer (`rag_corpus`).

- **Request:** `question`, and optionally `template`, one of `constitutional-validity`,
  `compare-procedures`, `summarize-case-law`, `check-citations`, `explain-judgment`,
  `understand-doctrine` (`study/templates.py`; the ids and openings are a contract with the
  frontend's `lib/study-data.ts`). Any other field or template is a `422`.
- **Frames:** `stage` (`retrieving`, `generating`, `validating`, each carrying the `job_id`),
  `token` (provisional text), then `done` with the result. Stop is `POST /jobs/{job_id}/cancel`.
- **Result:** `status` (`ok` or `insufficient_evidence`), `answer`, `verification_status` (the
  vocabulary Research Mode uses), `verification`, and `evidence`: each passage with its label,
  text, paragraph and the `case_uid` that opens its judgment.
- **Nothing is answered without passages.** No evidence, or no model, is `insufficient_evidence`
  with the reason in `verification.unsupported_claims`; passages that were found still come back.
  An answer naming an authority its passages do not contain is returned, labelled `unverified` or
  `partially_verified`, and its job is recorded as degraded.
- **A committed answer is kept** as a session of type `study` (`metadata.query`,
  `metadata.template`), with the question and the answer stored as its two messages; the `done`
  frame carries its `session_uid`. A stopped question, or one with no answer, keeps nothing. A
  dropped connection is not a Stop: the job finishes and the answer is kept.
- For `explain-judgment` and `check-citations` the answer is drawn from one judgment alone only
  when the question identifies it beyond doubt (an exact citation, a reviewed alias or its own
  title, alone at the top). Otherwise it is drawn from the corpus, like any other template.

Evidence everywhere now keeps its `case_uid` field (`utils/sanitize.py`): it is what lets a cited
source be opened. UUIDs inside prose — a query, an answer, a passage's text — are still masked.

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

Both full-text strategies, and boolean search, match and rank on the corpus's stored, indexed
vector columns (`legal_paragraphs.search_vector`, `legal_cases.case_search_vector`). Do not write
`to_tsvector('english', <text>)` in a `WHERE` clause over these tables: it returns the same rows
and cannot use the index, so it tokenises every paragraph in the corpus on every search. The query
side is unaccented to match (`immutable_unaccent`). The case vector covers title, parties, case
number, primary citation and summary.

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
| `compliance.sql` | Deletion requests and their per-store steps, notice acceptances, account deletions and their steps, email verifications |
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
| `scripts/verify_email.py` | Confirm an account's address by hand, or list accounts waiting on a code. Reports unless `--apply`. |
| `scripts/erase_closed_accounts.py` | Remove accounts that were closed before closing meant deleting. Dry run unless `--apply`. |
| `scripts/rotate_db_password.py` | Rotate the database password without displaying it; reports where a password has been committed. Dry run unless `--apply`. See `compliance/credential_rotation.md`. |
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
| `scripts/check_secrets.py` | Scan the tracked files of both repositories for credentials. Reports the file and line, never the value. Run it before a commit. |
| `compliance/tools/build_register.py` | Regenerate the control register from `compliance/rules.json` and `overrides.json`. `--check` fails if it is behind. |
| `compliance/tools/build_sbom.py` | Regenerate `requirements.lock`, the bills of materials and the licence inventory. `--check` fails if they are behind. |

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

- The plan limit `storage_gb` is stored and reported, and nothing refuses an upload because of it.
  Every other limit (`seats`, `exports_per_month`, `casespaces`, `external_shares`,
  `ai_runs_per_day`) and every allowance (`corpus_search`, `boolean_search`, `rag_corpus`,
  `research_presets`, `data_export`, `bulk_admin`) is enforced on the server. The `legacy` plan has
  every allowance and no limits, so a workspace without an entitlement row is unaffected.
- Accounts created before email confirmation existed have never confirmed their address. They
  are not locked out, and `GET /auth/session` reports `email_verified: false` for them.
- Accounts closed before closing meant deleting are still only marked deleted.
  `scripts/erase_closed_accounts.py` lists them and, with `--apply`, removes them.
- `EMBEDDING_MODEL` is read into settings, and `retrieval/embedder.py` loads `all-MiniLM-L6-v2` by
  name regardless.

`compliance/CONTROL_REGISTER.md` opens with the full list of gaps against the risk register.

## Known characteristics

- **Search cost follows how much matches, not the size of the corpus.** Measured on 9 October 2026,
  first page: "anticipatory bail" (338 judgments) 0.4 s, "Section 438" (745) 0.4 s, "State of
  Punjab" (8,960) 1.2 s, "Supreme Court" (40,908, most of the corpus) 5 to 7 s. A further page of
  any of them is a few milliseconds. Before the search used the stored vector columns every one of
  these was 40 to 70 seconds, for every page.
- **`POST /search/normal` searches paragraph text too.** The route sets `include_paragraphs =
  False` only when the field is `None`, and `SearchRequest.include_paragraphs` is declared `bool =
  True`, so that branch never runs. It no longer costs anything worth saving; making it live would
  change which results a normal search returns. That is an open product decision.
- **Boolean search** now takes under a second for an ordinary query and about 12 seconds for the
  broadest single term ("court"). It was measured at about 116 seconds before.
- **A ranked list is cached per process.** Two backend processes each build their own, in the same
  order. A change to the corpus, or a newly reviewed alias, shows in search up to ten minutes later.
- **An exact citation ranks a judgment that lists it level with the judgment that bears it.**
  `citation_search` scores membership of `all_citations` the same as the primary citation.
- **"Verified" means what was checked, and no more.** The citation check confirms every source
  label, named authority, reporter citation and quotation of six words or more against the
  passages. It does not judge whether each sentence follows from them. A real Study answer
  (qwen3:8b, 9 October 2026) took 48 seconds, 37 of them before the first token.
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
- `compliance/README.md` — the control register and the records kept against the risk register
  (`../Madhav_AI_India_Software_Legal_Regulatory_Penalty_Risk_Register.md`): what each control's
  state is, where it lives in the code, and which suite proves it
