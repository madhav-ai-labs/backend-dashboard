"""Three controls that were written down and not enforced.

    python Backend/scratchpad/access_controls_check.py

* **Platform staff need two-factor** before any platform capability answers.
* **A request body carries only the fields its route declares** on the routes
  that change who can do what — an extra `role` or `amount_paise` is refused,
  not dropped.
* **A plan's allowances and limits are enforced**: the four corpus allowances
  at the operation that spends them, and the counts of matters, live shared
  links and daily AI runs at the moment one more would be added. A limit stops
  the next one; it never removes what exists.

Risk register: SEC-003, SEC-007, INS-002, API-008, PAY-005, BILL-001, DOS-005, DOS-006. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from types import SimpleNamespace

from authz_fixture import Fixture, Suite
from authz_http import Api

import Backend.config as config
from Backend.authz import engine, entitlements, plans, registry
from Backend.authz.guard import AccessDenied
from Backend.authz.principal import clear_cache
from Backend.db import fetch_one
from Backend.orchestration import quotas, registry as operations
from Backend.orchestration.contracts import OrchestrationError, QueueClass, TenantContext

s = Suite("access controls")
fx = Fixture()
api = Api()


def fresh(user, org=None):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def plan_document(**changes) -> dict:
    """The Free plan's entitlement document, with some of it changed."""
    doc = plans.document(plans.spec("free"))
    doc["limits"] = {**doc["limits"], **changes.pop("limits", {})}
    without = changes.pop("without", ())
    doc["allowances"] = [a for a in doc["allowances"] if a not in without]
    return doc


def put_on(org_id: int, document: dict) -> None:
    fx.entitle(SimpleNamespace(id=org_id), "free", document=document)
    clear_cache()
    entitlements.clear_cache()


def detail(response) -> dict:
    body = response.json()
    return body.get("detail") if isinstance(body.get("detail"), dict) else {"message": body.get("detail")}


try:
    alice = fx.user("Alice")
    staff = fx.user("Staff")
    unprotected = fx.user("Unprotected")
    outsider = fx.user("Outsider")
    firm = fx.firm("Chambers Controls", owner=alice)
    fx.platform_staff(staff, "admin")
    fx.platform_staff(unprotected, "admin", two_factor=False)
    capability = "platform.settings.manage"

    # ------------------------------------------------------------------ 2FA
    s.section("platform staff need two-factor")
    s.check("this suite runs with sign-in enforced and the requirement on",
            config.get_settings().auth_disabled is False and config.get_settings().platform_require_2fa is True)
    s.check("staff with two-factor hold their capabilities",
            engine.authorize_capability(fresh(staff), capability).allowed)
    refused = engine.authorize_capability(fresh(unprotected), capability)
    s.check("staff without it are refused, for that reason", not refused.allowed and refused.reason == "MFA_REQUIRED",
            refused.reason)
    s.check("…for every platform capability", all(
        engine.authorize_capability(fresh(unprotected), c).reason == "MFA_REQUIRED"
        for c in registry.PLATFORM_CAPABILITIES))
    s.check("someone who is not staff is refused as not staff, two-factor or none",
            engine.authorize_capability(fresh(outsider), capability).reason == "PLATFORM_STAFF_REQUIRED")
    s.check("it does not touch what they can do in their own workspace",
            engine.authorize_capability(fresh(unprotected), "matter.create").allowed)
    S, U, O = api.as_user(staff), api.as_user(unprotected), api.as_user(outsider)
    s.check("the platform API answers staff with two-factor", S.get("/platform/share-settings").status_code == 200)
    r = U.get("/platform/share-settings")
    s.check("…and refuses staff without it, uniformly", r.status_code == 403
            and "MFA" not in r.text and "two-factor" not in r.text.lower(), r.text[:120])
    s.check("the app is told why, so the console can say so",
            U.get("/contexts").json().get("platform_mfa_required") is True
            and U.get("/authz/capabilities").json().get("platform_mfa_required") is True)
    s.check("…and is not told that about anyone else", S.get("/contexts").json().get("platform_mfa_required") is False
            and O.get("/contexts").json().get("platform_mfa_required") is False)
    s.check("the refusal is audited with its reason", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND reason_code = 'MFA_REQUIRED'",
        [unprotected.id])["n"] >= 1)
    real_settings = config.get_settings
    try:
        config.get_settings = lambda: SimpleNamespace(platform_require_2fa=False, auth_disabled=False)
        s.check("the deployment can switch the requirement off", engine.staff_mfa_missing(fresh(unprotected)) is False)
        config.get_settings = lambda: SimpleNamespace(platform_require_2fa=True, auth_disabled=True)
        s.check("with sign-in not enforced there is no second factor to demand",
                engine.staff_mfa_missing(fresh(unprotected)) is False)
    finally:
        config.get_settings = real_settings
    s.check("…and it is back on afterwards", engine.staff_mfa_missing(fresh(unprotected)) is True)

    # --------------------------------------------------------------- strict
    s.section("a body carries only what its route declares")
    A = api.as_user(alice, firm)
    anon = api.anonymous()
    r = anon.post("/auth/login", json={"email": alice.email, "password": "x", "role": "admin"})
    s.check("sign-in refuses an extra field, naming it", r.status_code == 422 and "role" in r.text
            and "extra" in r.text.lower(), r.text[:200])
    r = anon.post("/auth/register", json={"email": fx.external_email("new"), "password": "Long-enough-pass-1",
                                          "full_name": "New Person", "is_platform_staff": True})
    s.check("registration refuses one too", r.status_code == 422 and "is_platform_staff" in r.text, r.text[:200])
    P = api.as_user(alice)
    r = P.patch("/account/profile", json={"full_name": "Alice Renamed", "status": "deleted"})
    s.check("a profile edit cannot smuggle a status", r.status_code == 422 and fetch_one(
        "SELECT status, full_name FROM app_users WHERE id = %s", [alice.id])["full_name"] != "Alice Renamed", r.text[:160])
    r = A.post("/org/invitations", json={"email": fx.external_email("hire"), "role": "junior_lawyer",
                                         "organization_id": 1})
    s.check("an invitation cannot name another organization", r.status_code == 422 and "organization_id" in r.text,
            r.text[:200])
    r = A.post("/billing/subscriptions", json={"plan_code": "firm_monthly", "seats": 2, "amount_paise": 1})
    s.check("a checkout cannot name its own price", r.status_code == 422 and "amount_paise" in r.text, r.text[:200])
    r = A.patch("/org/policy", json={"export_enabled": True, "bypass_walls": True})
    s.check("a policy change cannot invent a policy", r.status_code == 422 and "bypass_walls" in r.text, r.text[:200])
    r = A.post("/org/retention/organization", json={"state": "archived", "purge_now": True})
    s.check("a retention change cannot add a purge", r.status_code == 422 and "purge_now" in r.text, r.text[:200])
    r = A.post("/workspaces", json={"title": "Lenient by design", "surprise": 1})
    s.check("content routes keep the lenient default (the boundary is deliberate)", r.status_code == 200, r.text[:160])
    spec = api.app.openapi()
    strict_prefixes = ("/auth/", "/account/", "/org/", "/organizations", "/billing/", "/platform/", "/shares",
                       "/exports", "/external/", "/contexts/", "/invitations/", "/matters/")
    loose = []
    for path, ops in spec["paths"].items():
        if not path.startswith(strict_prefixes) or path.startswith("/billing/webhooks/"):
            continue
        for method, op in ops.items():
            ref = ((((op.get("requestBody") or {}).get("content") or {}).get("application/json") or {})
                   .get("schema") or {}).get("$ref")
            if ref and spec["components"]["schemas"][ref.rsplit("/", 1)[1]].get("additionalProperties") is not False:
                loose.append(f"{method.upper()} {path}")
    s.check("every JSON body on those routes is strict", not loose, loose[:6])

    # ---------------------------------------------------------------- limits
    s.section("a plan's limits stop the next one")
    pat = fx.user("Pat")
    P = api.as_user(pat)
    s.check("a new Personal workspace is on the Free plan, with its stated numbers",
            entitlements.load(pat.personal_id).limit("casespaces") == 10
            and entitlements.load(pat.personal_id).limit("external_shares") == 3
            and entitlements.load(pat.personal_id).limit("ai_runs_per_day") == 50)
    put_on(pat.personal_id, plan_document(limits={"casespaces": 2, "external_shares": 1}))
    first = P.post("/workspaces", json={"title": "First matter"})
    second = P.post("/workspaces", json={"title": "Second matter"})
    third = P.post("/workspaces", json={"title": "Third matter"})
    s.check("matters inside the limit are created", first.status_code == 200 and second.status_code == 200,
            (first.status_code, second.status_code))
    s.check("the one past it is refused, naming the limit", third.status_code == 409
            and detail(third).get("code") == "plan_limit" and "2 matters" in detail(third).get("message", ""),
            third.text[:200])
    s.check("…and nothing was created", P.get("/workspaces?count_only=true").json()["count"] == 2)
    s.check("…and the refusal is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND reason_code = 'ENTITLEMENT_LIMIT'",
        [pat.id])["n"] == 1)
    P.delete(f"/workspaces/{first.json()['matter_uid']}")
    s.check("deleting one frees its place at once", P.post("/workspaces", json={"title": "Third matter"}).status_code == 200)
    put_on(pat.personal_id, plan_document(limits={"casespaces": 1, "external_shares": 1}))
    s.check("lowering the limit removes nothing", P.get("/workspaces?count_only=true").json()["count"] == 2)
    s.check("…it only stops the next one", P.post("/workspaces", json={"title": "Fourth"}).status_code == 409)
    s.check("an unlimited plan is not counted at all",
            all(A.post("/workspaces", json={"title": f"Firm matter {i}"}).status_code == 200 for i in range(3)))

    doc_one = fx.document(pat.personal_id, pat, classification="client_shareable")
    doc_two = fx.document(pat.personal_id, pat, classification="client_shareable")
    share = P.post("/shares", json={"resource_type": "document", "resource_uid": doc_one.uid,
                                    "email": fx.external_email("client"), "verbs": ["view"]})
    over = P.post("/shares", json={"resource_type": "document", "resource_uid": doc_two.uid,
                                   "email": fx.external_email("other"), "verbs": ["view"]})
    s.check("a shared link inside the limit is created", share.status_code == 201, share.text[:160])
    s.check("the one past it is refused, naming the limit", over.status_code == 409
            and detail(over).get("code") == "plan_limit" and "1 active shared link" in detail(over).get("message", ""),
            over.text[:200])
    revoked = P.post(f"/shares/{share.json()['uid']}/revoke", json={"reason": "no longer needed"})
    again = P.post("/shares", json={"resource_type": "document", "resource_uid": doc_two.uid,
                                    "email": fx.external_email("other"), "verbs": ["view"]})
    s.check("revoking one frees its place", revoked.status_code == 200 and again.status_code == 201,
            (revoked.status_code, again.status_code, again.text[:120]))

    class CountingCursor:
        """Answers the one count the daily check asks for."""

        def __init__(self, used: int):
            self.used, self.asked = used, 0

        def execute(self, _sql, _params):
            self.asked += 1

        def fetchone(self):
            return {"n": self.used}

    put_on(pat.personal_id, plan_document(limits={"ai_runs_per_day": 5}))
    tenant = TenantContext(pat.personal_id, pat.id)
    cur = CountingCursor(4)
    checked: list = []
    quotas._plan_ai_runs(cur, tenant, QueueClass.AI, checked)
    s.check("an AI run inside the day's count is admitted, and the check is recorded",
            cur.asked == 1 and checked and checked[0].metric == "ai_runs_per_day" and checked[0].limit == 5)
    error = Suite.raises(quotas._plan_ai_runs, CountingCursor(5), tenant, QueueClass.AI, [])
    s.check("the one past it is refused as a quota, with when to come back",
            isinstance(error, OrchestrationError) and error.code == "quota_exceeded" and "5 runs" in error.detail
            and 0 < (error.retry_after_s or 0) <= 86400, repr(error))
    cur = CountingCursor(999)
    quotas._plan_ai_runs(cur, tenant, QueueClass.HEAVY, [])
    s.check("a search is not an AI run", cur.asked == 0)
    quotas._plan_ai_runs(cur, TenantContext(pat.personal_id, None, system=True), QueueClass.AI, [])
    s.check("platform work has no plan to count", cur.asked == 0)
    quotas._plan_ai_runs(cur, TenantContext(firm.id, alice.id), QueueClass.AI, [])
    s.check("an unlimited plan is not counted", cur.asked == 0)

    # ------------------------------------------------------------ allowances
    s.section("a plan's allowances are checked where they are spent")
    spends = {"search.normal": "corpus_search", "search.research": "corpus_search", "search.chat": "corpus_search",
              "search.boolean": "boolean_search", "research.preset": "research_presets",
              "research.generate": "research_presets", "rag.answer": "rag_corpus", "rag.answer_stream": "rag_corpus",
              "study.answer": "rag_corpus"}
    operations.load_operations()
    put_on(pat.personal_id, plan_document())
    tenant = TenantContext(pat.personal_id, pat.id)
    s.check("with the allowance, every corpus operation is authorized",
            all(Suite.raises(operations.get(name).authorize, tenant, {}) is None for name in spends))
    for allowance in sorted(set(spends.values())):
        put_on(pat.personal_id, plan_document(without=[allowance]))
        outcome = {name: Suite.raises(operations.get(name).authorize, tenant, {}) for name in spends}
        refused = sorted(n for n, e in outcome.items() if isinstance(e, AccessDenied)
                         and e.decision.reason == "ENTITLEMENT_MISSING")
        expected = sorted(n for n, a in spends.items() if a == allowance)
        s.check(f"without `{allowance}`, exactly the operations that spend it are refused", refused == expected,
                (refused, expected))
    put_on(pat.personal_id, plan_document(without=["corpus_search"]))
    r = P.post("/search/normal", json={"query": "anticipatory bail", "limit": 5})
    s.check("over HTTP that is a plain refusal, before any search runs", r.status_code == 403, (r.status_code, r.text[:120]))
    system = TenantContext(pat.personal_id, None, system=True)
    s.check("platform work is not weighed against a customer's plan",
            all(Suite.raises(operations.get(name).authorize, system, {}) is None for name in spends))
    s.check("the firm, on an unlimited plan, is unaffected throughout",
            all(Suite.raises(operations.get(name).authorize, TenantContext(firm.id, alice.id), {}) is None
                for name in spends))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
