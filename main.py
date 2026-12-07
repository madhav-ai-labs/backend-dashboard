"""Madhav-ai Backend v5 — production-grade, local-testable FastAPI backend.

Backend is intentionally separate from the database package. It reads only
Backend/.env and talks to the PostgreSQL schema-v4 database.
"""
from __future__ import annotations

import logging
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware

_BACKEND_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    candidate_str = str(candidate)
    if candidate_str not in sys.path:
        sys.path.insert(0, candidate_str)

from Backend.admin.router import router as admin_router
from Backend.account.router import router as account_router
from Backend.auth.router import router as auth_router
from Backend.notifications.router import router as notifications_router
from Backend.artifacts.router import router as artifacts_router
from Backend.boolean.router import router as boolean_router
from Backend.cases.router import router as cases_router
from Backend.auth.context import NotAuthenticated
from Backend.auth.middleware import AuthMiddleware
from Backend.authz.admin import AdminError
from Backend.authz.admin_router import router as org_admin_router
from Backend.billing.router import router as billing_router
from Backend.billing.service import BillingError
from Backend.provisioning.router import router as provisioning_router
from Backend.provisioning.service import ProvisioningError
from Backend.exports.router import router as exports_router
from Backend.provisioning.bulk import BulkError
from Backend.exports.service import ExportError
from Backend.retention.holds import HoldError
from Backend.retention.router import router as retention_router
from Backend.retention.deletion import DeletionError
from Backend.retention.service import RetentionError
from Backend.support.router import router as support_router
from Backend.support.service import SupportError
from Backend.authz.entitlements import LimitReached
from Backend.authz.guard import AccessDenied
from Backend.commercial.grants import GrantError
from Backend.commercial.refunds import RefundError
from Backend.commercial.router import router as commercial_router
from Backend.directory import DirectoryError
from Backend.directory.router import router as directory_router
from Backend.governance.approvals import ApprovalError, ApprovalRequired
from Backend.operations import OperationsError
from Backend.trust import TrustError
from Backend.automation import AutomationError
from Backend.automation.router import router as automation_router
from Backend.comms import CommsError
from Backend.comms.router import router as comms_router
from Backend.governance.router import router as approvals_router
from Backend.trust.router import router as trust_router
from Backend.operations.router import router as operations_router
from Backend.product.flags import FlagError
from Backend.product.router import router as product_router, public_router as registry_router
from Backend.product.service import RegistryError
from Backend.security.stepup import StepUpRequired
from Backend.authz.router import router as authz_router
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.router import router as casespace_router
from Backend.casespace.research.router import router as casespace_research_router
from Backend.casespace.scope import ScopeError
# Imported for its side effect: `register()` attaches the client-update
# producer to `casespace.facts.after_apply("next_hearing_date")`, the same way
# `casespace/hearings.py` attaches its own hook at import. Without this line
# the spine is installed and nothing ever emits into it. The producer is inert
# until `schema/client_comms.sql` is applied — it checks `policy.installed()`
# first — so importing it on a deployment without the schema does nothing.
from Backend.client_comms import producers as _client_comms_producers  # noqa: F401
from Backend.client_comms.clients import ClientError
from Backend.client_comms.consent import ConsentError
from Backend.client_comms.router import router as client_comms_router
from Backend.client_comms.updates import UpdateError
# Outbound webhooks. Like client_comms, every route answers 503
# webhooks_not_installed until `schema/webhooks.sql` is applied.
from Backend.webhooks.endpoints import WebhookError
from Backend.webhooks.router import router as webhooks_router
from Backend.config import get_settings
from Backend.db import close_pool, init_pool
from Backend.documents.router import router as documents_router
from Backend.drafting.drafting_router import router as drafting_router
from Backend.format_profiles.router import router as format_profiles_router
from Backend.events.router import router as events_router
from Backend.healing.router import router as healing_router
from Backend.orchestration.contracts import OrchestrationError
from Backend.orchestration.interactive import InteractiveRateLimitMiddleware
from Backend.orchestration.router import router as orchestration_router
from Backend.organizations.router import router as organizations_router
from Backend.models import ChatRequest
from Backend.policies.router import router as policies_router
from Backend.study.router import router as study_router
from Backend.policies.service import PolicyError
from Backend.precedent.router import router as precedent_router
from Backend.rag.router import router as rag_router
from Backend.research.router import router as research_router
from Backend.retrieval.router import route_query
from Backend.search.search_router import router as search_router
from Backend.security import logging as security_logging, startup as security_startup
from Backend.security.middleware import SecurityMiddleware
from Backend.sessions.router import router as sessions_router
from Backend.sharing.external import ExternalError
from Backend.sharing.external_router import router as external_router
from Backend.sharing.router import router as sharing_router
from Backend.sharing.service import ShareError
from Backend.traditional.router import router as traditional_router
from Backend.workspaces.router import router as workspaces_router
from Backend.cases.service import get_case_viewer

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
# Before anything logs: query strings out of the access log, credentials and
# addresses out of everything else.
security_logging.install()
log = logging.getLogger("madhav.backend")
settings = get_settings()
# Before any route exists: outside a local environment, running without
# sign-in is a startup error rather than a setting (security/startup.py).
security_startup.enforce(settings)


@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("Starting %s %s", settings.app_name, settings.app_version)
    try:
        init_pool()
        log.info("Database pool ready")
    except Exception as exc:
        # Keep app bootable for frontend development; /admin/health/full will show DB error.
        log.error("Database pool initialization failed: %s", exc)

    # Authorization bootstrap: the platform context background work runs in,
    # and the Madhav.ai team named in PLATFORM_STAFF_EMAILS.
    try:
        from Backend.authz import contexts

        contexts.platform_context_id()
        emails = [e.strip() for e in settings.platform_staff_emails.split(",") if e.strip()]
        if emails:
            contexts.bootstrap_platform_staff(emails)
    except Exception as exc:
        log.error("Authorization bootstrap failed: %s", exc)

    # Request orchestration v3: recover what a previous process left (expired
    # leases, the queue backend, breaker state), then start the FAST / AI / HEAVY
    # pools, outbox relay, watchdog and health probes. They share this process's
    # model scheduler, which is why they run here — healing included.
    from Backend.orchestration import recovery, workers

    try:
        recovery.recover()
    except Exception as exc:  # recovery must never stop the API booting
        log.error("Orchestration recovery failed: %s", exc)
    try:
        workers.start()
    except Exception as exc:
        log.error("Orchestration workers failed to start: %s", exc)
    try:
        yield
    finally:
        # Stop taking jobs and hand running ones back to the queue before the pool closes.
        workers.stop()
        close_pool()


app = FastAPI(
    title="Madhav-ai Legal Productivity Backend",
    description="Schema-v4 compatible backend for legal search, research, workspace, RAG guardrails, documents, artifacts, precedent intelligence and local testing.",
    version=settings.app_version,
    lifespan=lifespan,
)

# Resolves the session cookie into the request identity, and (only when
# AUTH_DISABLED is false) rejects anything unauthenticated outside the exempt
# list. Added BEFORE CORSMiddleware on purpose: Starlette makes the
# last-added middleware outermost, and a 401 that skips the CORS layer
# reaches the browser as an opaque CORS failure instead of a readable error.
# Innermost of the three: runs after AuthMiddleware has resolved who is asking,
# so the interactive rate limit is per user rather than per address.
app.add_middleware(InteractiveRateLimitMiddleware)
app.add_middleware(AuthMiddleware)
# Outside authentication and inside CORS: the request id, the Origin check, the
# anonymous rate limit and the response headers apply to every request, a 401
# included, and a refusal issued here still reaches the browser readable.
app.add_middleware(SecurityMiddleware)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=settings.cors_allow_credentials,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Core routers
app.include_router(search_router)
app.include_router(boolean_router)
app.include_router(cases_router)
app.include_router(workspaces_router)
app.include_router(sessions_router)
app.include_router(rag_router)
app.include_router(research_router)
app.include_router(precedent_router)
app.include_router(artifacts_router)
app.include_router(events_router)
app.include_router(organizations_router)
app.include_router(documents_router)
app.include_router(drafting_router)
# Its own prefix on purpose: a matter's drafting screens may not name a
# `/drafting/…` route, and need the page geometry before a draft exists.
app.include_router(format_profiles_router)
app.include_router(admin_router)
app.include_router(orchestration_router)
app.include_router(healing_router)
app.include_router(traditional_router)

# Accounts. `auth` must stay reachable without a session -- it is how you get
# one; `auth.middleware` exempts it explicitly.
app.include_router(auth_router)
app.include_router(account_router)
app.include_router(notifications_router)

# Contexts, organization administration, sharing. `external` serves the
# external viewer; the middleware gives it no member identity at all.
app.include_router(authz_router)
app.include_router(org_admin_router)
# Self-serve billing. Its webhook is exempt from the session middleware and
# authenticates with the provider's HMAC instead (see billing/webhooks.py).
app.include_router(billing_router)
# Platform provisioning: the one service the console, the API and the CLI share.
app.include_router(provisioning_router)
# The product and capability registry, and feature flags. Staff only; the one
# route a signed-in customer may reach is mounted separately, outside the
# /platform prefix, so that prefix stays wholly internal.
app.include_router(product_router)
app.include_router(registry_router)
# People and organizations, as the staff see them: accounts, memberships,
# seats, lifecycle and classification. Reads no customer work, which
# `authz_leakage_check` enforces by reading the source.
app.include_router(directory_router)
# The commercial record, and the two decisions that move value: a refund, which
# needs two people, and complimentary access, which is always bounded.
app.include_router(commercial_router)
# Operations: what is failing across every tenant, incidents and support
# cases. Shapes only — never a payload, a result or an error's own words.
app.include_router(operations_router)
# Trust and governance: privacy obligations, the security signals the audit
# stream was already recording, chain verification across every tenant, and the
# compliance evidence bundle.
app.include_router(trust_router)
# Approvals: the second person's door. Eight capabilities raise a request that
# nothing could answer until this router existed -- the engine was complete and
# the workflow was a dead end.
app.include_router(approvals_router)
# Communications: announcements to an audience chosen from platform facts, and
# delivery evidence that stops exactly where SMTP's knowledge stops.
app.include_router(comms_router)
# Automation: the fourteen maintenance steps, which ran and recorded nothing.
app.include_router(automation_router)
# Support access: staff-only, two-person, and refused every resource action.
app.include_router(support_router)
# Retention, deletion and legal hold: a data lifecycle of its own, never
# driven by billing.
app.include_router(retention_router)
# Durable, expiring data exports.
app.include_router(exports_router)
app.include_router(sharing_router)
app.include_router(external_router)
# Published notices and their acceptance. Reading needs no session.
app.include_router(policies_router)
app.include_router(study_router)
# CaseSpace: what is recorded about one matter, and the one door through which
# its content reaches a model.
app.include_router(casespace_router)
app.include_router(casespace_research_router)
app.include_router(client_comms_router)
app.include_router(webhooks_router)


@app.get("/")
def root():
    return {
        "service": settings.app_name,
        "version": settings.app_version,
        "status": "running",
        "docs": "/docs",
        "auth_disabled": settings.auth_disabled,
    }


@app.get("/health")
def health():
    return {
        "status": "ok",
        "service": settings.app_name,
        "version": settings.app_version,
        "environment": settings.environment,
        "auth_disabled": settings.auth_disabled,
    }


@app.exception_handler(OrchestrationError)
async def orchestration_error(_: Request, err: OrchestrationError):
    """Every classified refusal or failure: its taxonomy status, a readable
    `detail`, the structured `error`, and Retry-After where waiting helps."""
    from Backend.orchestration.request_manager import error_response

    return error_response(err)


def _error(status: int, code: str, message: str, headers: dict | None = None):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=status, content={"detail": {"code": code, "message": message}},
                        headers=headers)


@app.exception_handler(AccessDenied)
async def access_denied(_: Request, err: AccessDenied):
    """Uniform refusals. A resource the caller may not reach is "not found" —
    indistinguishable from one that does not exist. The reason is in the
    audit stream, never in the response."""
    if err.not_found:
        return _error(404, "not_found", err.public_detail)
    return _error(403, "permission_denied", err.public_detail)


@app.exception_handler(NotAuthenticated)
async def not_authenticated(_: Request, __: NotAuthenticated):
    return _error(401, "not_authenticated", "Sign in to continue.")


@app.exception_handler(AdminError)
async def admin_error(_: Request, err: AdminError):
    return _error({"invalid": 422, "conflict": 409, "not_found": 404}.get(err.code, 400), err.code, err.message)


@app.exception_handler(BulkError)
async def bulk_error(_: Request, err: BulkError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(ExportError)
async def export_error(_: Request, err: ExportError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(RetentionError)
async def retention_error(_: Request, err: RetentionError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(HoldError)
async def hold_error(_: Request, err: HoldError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(DeletionError)
async def deletion_error(_: Request, err: DeletionError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(LimitReached)
async def plan_limit_reached(_: Request, err: LimitReached):
    return _error(err.status, err.code, err.message)


@app.exception_handler(ScopeError)
async def scope_error(_: Request, err: ScopeError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(ContextError)
async def context_error(_: Request, err: ContextError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(FieldError)
async def field_error(_: Request, err: FieldError):
    # A field or a value that cannot be recorded. The sentence is ours.
    return _error(422, "invalid_value", str(err))


@app.exception_handler(PolicyError)
async def policy_error(_: Request, err: PolicyError):
    from fastapi.responses import JSONResponse

    # `data` is what is missing, or what the current version is: the form needs it.
    return JSONResponse(status_code=err.status,
                        content={"detail": {"code": err.code, "message": err.message, **err.data}})


@app.exception_handler(SupportError)
async def support_error(_: Request, err: SupportError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(StepUpRequired)
async def step_up_required(_: Request, err: StepUpRequired):
    """Prove who you are again before this action runs. `code` tells the client
    which of three things to do: ask for a password, say the code was wrong, or
    say the account has no credential to confirm with."""
    return _error(err.status, err.code, err.message)


@app.exception_handler(ApprovalRequired)
async def approval_required(_: Request, err: ApprovalRequired):
    """Not an error: the first attempt at an action needing two people *raises
    the request*, and this tells the caller what it is now waiting for. The
    body carries the approval so a screen can show it rather than guess."""
    from fastapi.responses import JSONResponse

    from Backend.db import to_jsonable

    return JSONResponse(status_code=err.status, content={
        "detail": {"code": err.code,
                   "message": "This action needs a second person's approval.",
                   "approval": to_jsonable(err.approval)}})


@app.exception_handler(ApprovalError)
async def approval_error(_: Request, err: ApprovalError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(RegistryError)
async def registry_error(_: Request, err: RegistryError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(FlagError)
async def flag_error(_: Request, err: FlagError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(DirectoryError)
async def directory_error(_: Request, err: DirectoryError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(RefundError)
async def refund_error(_: Request, err: RefundError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(GrantError)
async def grant_error(_: Request, err: GrantError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(OperationsError)
async def operations_error(_: Request, err: OperationsError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(TrustError)
async def trust_error(_: Request, err: TrustError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(CommsError)
async def comms_error(_: Request, err: CommsError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(AutomationError)
async def automation_error(_: Request, err: AutomationError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(ProvisioningError)
async def provisioning_error(_: Request, err: ProvisioningError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(BillingError)
async def billing_error(_: Request, err: BillingError):
    return _error(err.status, err.code, err.message)


@app.exception_handler(ShareError)
async def share_error(_: Request, err: ShareError):
    status = {"invalid": 422, "classification": 422, "conflict": 409, "ineligible": 409,
              "not_found": 404}.get(err.code, 400)
    return _error(status, err.code, err.message)


@app.exception_handler(ClientError)
async def client_error(_: Request, err: ClientError):
    status = {"invalid": 422, "conflict": 409, "not_found": 404,
              # The schema is not applied: the feature is absent, not broken.
              # Same answer CaseSpace gives for its own unapplied schema.
              "not_installed": 503}.get(err.code, 400)
    return _error(status, err.code, err.message)


@app.exception_handler(ConsentError)
async def consent_error(_: Request, err: ConsentError):
    status = {"invalid": 422, "not_found": 404,
              # No published privacy notice to record consent against. A
              # conflict, not a validation failure: the request was well formed
              # and the deployment is not ready to answer it.
              "no_notice": 409, "not_installed": 503}.get(err.code, 400)
    return _error(status, err.code, err.message)


@app.exception_handler(UpdateError)
async def update_error(_: Request, err: UpdateError):
    status = {"invalid": 422, "conflict": 409, "not_found": 404,
              "not_entitled": 402, "not_installed": 503}.get(err.code, 400)
    return _error(status, err.code, err.message)


@app.exception_handler(WebhookError)
async def webhook_error(_: Request, err: WebhookError):
    status = {"invalid": 422, "conflict": 409, "not_found": 404,
              # The deployment has no signing key. A conflict, not a validation
              # failure: the request was well formed and the server is not in a
              # state to sign what it would produce.
              "not_configured": 409, "not_installed": 503}.get(err.code, 400)
    return _error(status, err.code, err.message)


@app.exception_handler(ExternalError)
async def external_error(_: Request, err: ExternalError):
    return _error(err.status, err.code, err.message, {"Cache-Control": "no-store"})


@app.post("/chat")
def chat(request: ChatRequest, http_request: Request = None):
    """Frontend compatibility endpoint.

    Maps the chat UI into a normal or research search. `mode: "study"` is still
    accepted and still only searches: the response says so
    (`study.answered: false`) and names the route that answers a study question,
    `POST /study/answer/stream`.

    This used to say it worked without auth. It does not: it is deliberately
    NOT in auth.middleware's exempt list, so it requires a session like every
    other data route once AUTH_DISABLED is false.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        return _legacy_chat(request)
    _, outcome = rm.run("search.chat", request.model_dump(mode="json"), idempotency_key=rm.idempotency_key_from(http_request))
    return outcome.get("result") if outcome.get("result") is not None else outcome


def _legacy_chat(request: ChatRequest):
    """ORCHESTRATION_ENFORCED=false only."""
    start = time.time()
    try:
        result = route_query(request.mode, request.query, filters=request.filters, limit=20)
        result["latency_ms"] = round((time.time() - start) * 1000, 2)
        return result
    except Exception as exc:
        from Backend.security.errors import report

        raise HTTPException(status_code=500, detail=report(log, exc, "chat search"))


@app.get("/case/{case_uid_or_id}")
def legacy_case(case_uid_or_id: str, query: str | None = None):
    payload = get_case_viewer(case_uid_or_id, query=query)
    if not payload:
        raise HTTPException(status_code=404, detail="Case not found")
    return payload


def run() -> None:
    uvicorn.run("Backend.main:app", host="0.0.0.0", port=8000, reload=False)


if __name__ == "__main__":
    run()
