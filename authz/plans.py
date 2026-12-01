"""The plan catalogue.

Plans are **data**: `plan_catalogue` and `plan_versions` are the source of truth
at runtime, editable from the platform console without a deployment. This module
is the seed and the schema for that data — the starter catalogue, and the
validation every write goes through.

    seed(cur)                       -> upsert the starter catalogue
    spec(plan_code)                 -> PlanSpec | None
    document(spec, *, seats=None)   -> the entitlement document a version holds
    validate_document(document)     -> the same document, checked

**The prices here are placeholders.** Madhav.ai has not decided its public
pricing, so every paid version is flagged `placeholder_price` and the billing
screen labels it as indicative. Nothing in application code reads an amount;
the amount exists because a subscription needs one.

Three rules this file exists to keep:

1. The catalogue never grants access. It describes what a plan includes; a
   subscription or contract turns that into an entitlement
   (`authz/entitlements.py`), and only then does the engine see it.
2. A price or content change is a NEW version. Existing subscriptions point at
   the version they bought, so editing the catalogue cannot move a customer who
   is already paying.
3. `legacy*` plans are a deliberate, auditable grandfather: every feature, every
   allowance, no seat limit. They are what makes introducing this layer
   non-breaking for contexts that predate it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from Backend.authz import registry

#: Everything the product can do, for the plans that include all of it.
_ALL_FEATURES: tuple[str, ...] = tuple(registry.FEATURES)
_ALL_ALLOWANCES: tuple[str, ...] = tuple(registry.ALLOWANCES)

#: What a self-serve plan gets without a negotiated contract: no service
#: credentials, no bulk administration, no external model transfer.
_SELF_SERVE_ALLOWANCES: tuple[str, ...] = tuple(
    a for a in _ALL_ALLOWANCES if a not in ("api_access", "bulk_admin", "external_llm")
)

#: The limit keys a plan may set. `None` always means unlimited. Values are
#: data: the platform console edits them, and nothing here hardcodes a number
#: into a code path.
LIMIT_KEYS: tuple[str, ...] = (
    "seats",                # NULL = unlimited; per-seat plans take it from the subscription quantity
    "storage_gb",           # recorded and surfaced; not an upload block yet (see notes in entitlements.py)
    "exports_per_month",
    "ai_runs_per_day",
    "casespaces",
    "external_shares",
    "client_messages_per_month",   # client updates sent on an external channel
)


@dataclass(frozen=True)
class PlanSpec:
    code: str
    name: str
    audience: str                       # individual | firm | enterprise | platform | legacy
    description: str
    features: tuple[str, ...]
    allowances: tuple[str, ...]
    limits: dict[str, int | None]
    amount_paise: int = 0
    currency: str = "INR"
    billing_period: str = "none"        # none | monthly | annual | one_time | custom
    per_seat: bool = False
    min_seats: int = 1
    self_serve: bool = False
    sort_order: int = 100
    #: True while the amount is a starter placeholder rather than decided pricing.
    placeholder_price: bool = False
    notes: str = ""
    extra: dict[str, Any] = field(default_factory=dict)


_UNLIMITED: dict[str, int | None] = {k: None for k in LIMIT_KEYS}

PLACEHOLDER_NOTE = ("PLACEHOLDER amount — not Madhav.ai's public pricing. "
                    "Set the real price from the platform console before launch.")

PLANS: tuple[PlanSpec, ...] = (
    # -- grandfather ---------------------------------------------------------
    # Everything, unlimited. What every context that predates the commercial
    # layer is backfilled onto, so nobody loses access the day it ships.
    PlanSpec("legacy", "Legacy (grandfathered)", "legacy",
             "Everything, unlimited. Assigned by backfill to contexts that predate the plan catalogue.",
             _ALL_FEATURES, _ALL_ALLOWANCES, dict(_UNLIMITED), sort_order=900),
    PlanSpec("legacy_individual", "Legacy personal workspace", "legacy",
             "A Personal workspace created before the plan catalogue existed.",
             _ALL_FEATURES, _ALL_ALLOWANCES, dict(_UNLIMITED), sort_order=901),
    PlanSpec("legacy_firm", "Legacy organization", "legacy",
             "An organization created before the plan catalogue existed.",
             _ALL_FEATURES, _ALL_ALLOWANCES, dict(_UNLIMITED), sort_order=902),

    # -- the platform tenant -------------------------------------------------
    PlanSpec("platform", "Madhav.ai platform", "platform",
             "The system tenant: corpus prefetch, healing and other platform work.",
             _ALL_FEATURES, _ALL_ALLOWANCES, dict(_UNLIMITED), sort_order=990),

    # -- free ----------------------------------------------------------------
    # Deliberately generous: a Personal workspace must remain genuinely usable,
    # and nobody signing up today should find the product narrower than it was.
    PlanSpec("free", "Free", "individual",
             "A Personal workspace for trying Madhav.ai: research, drafting and your own matters.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES,
             {**_UNLIMITED, "seats": 1, "storage_gb": 5, "exports_per_month": 10,
              "ai_runs_per_day": 50, "casespaces": 10, "external_shares": 3,
              # Enough to try the channel on a real matter, not enough to run a
              # practice on. Every other plan is unlimited by `_UNLIMITED`,
              # which is a commercial decision still open — see the plan's §9.5.
              "client_messages_per_month": 20},
             sort_order=10),

    # -- individual, self-serve ---------------------------------------------
    PlanSpec("individual_monthly", "Individual — monthly", "individual",
             "For a lawyer practising on their own. Billed monthly.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES,
             {**_UNLIMITED, "seats": 1, "storage_gb": 50, "exports_per_month": 100,
              "ai_runs_per_day": 300},
             amount_paise=99900, billing_period="monthly", self_serve=True,
             placeholder_price=True, notes=PLACEHOLDER_NOTE, sort_order=20),
    PlanSpec("individual_annual", "Individual — annual", "individual",
             "For a lawyer practising on their own. Billed once a year.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES,
             {**_UNLIMITED, "seats": 1, "storage_gb": 50, "exports_per_month": 100,
              "ai_runs_per_day": 300},
             amount_paise=999000, billing_period="annual", self_serve=True,
             placeholder_price=True, notes=PLACEHOLDER_NOTE, sort_order=21),

    # -- firm, before anything is bought ------------------------------------
    # What an organization created in the app gets until it subscribes or a
    # contract is provisioned. Seats are UNLIMITED on purpose: a firm that has
    # just created its workspace must be able to invite its people, and a limit
    # nobody agreed to is not a limit worth enforcing. The restriction that
    # matters here is time, which the subscription or contract supplies later.
    PlanSpec("firm_trial", "Firm — getting started", "firm",
             "A new organization workspace, before a subscription or contract is in place.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES + ("bulk_admin",), dict(_UNLIMITED),
             billing_period="none", sort_order=25),

    # -- firm, per seat ------------------------------------------------------
    # `seats` stays None in the document: a per-seat plan takes its seat limit
    # from the subscription's quantity, which is what the customer paid for.
    # Self-serve for firms is off until a platform setting turns it on
    # (`billing.self_serve_firm_plans`), because a firm that grows past a failed
    # card is the case the enterprise contract path exists for.
    PlanSpec("firm_monthly", "Firm — monthly, per seat", "firm",
             "For a chambers or firm working together. Billed monthly, per seat.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES + ("bulk_admin",),
             {**_UNLIMITED, "storage_gb": 200, "exports_per_month": 500},
             amount_paise=149900, billing_period="monthly", per_seat=True, min_seats=2,
             self_serve=True, placeholder_price=True, notes=PLACEHOLDER_NOTE, sort_order=30),
    PlanSpec("firm_annual", "Firm — annual, per seat", "firm",
             "For a chambers or firm working together. Billed once a year, per seat.",
             _ALL_FEATURES, _SELF_SERVE_ALLOWANCES + ("bulk_admin",),
             {**_UNLIMITED, "storage_gb": 200, "exports_per_month": 500},
             amount_paise=1499000, billing_period="annual", per_seat=True, min_seats=2,
             self_serve=True, placeholder_price=True, notes=PLACEHOLDER_NOTE, sort_order=31),

    # -- enterprise ----------------------------------------------------------
    # No price and never self-serve: the contract carries the terms, and
    # `entitlements.derive` reads them from `commercial_contracts`.
    PlanSpec("enterprise", "Enterprise", "enterprise",
             "A negotiated contract: seats, features, storage, support and term agreed with Madhav.ai.",
             _ALL_FEATURES, _ALL_ALLOWANCES, dict(_UNLIMITED),
             billing_period="custom", sort_order=40),
)

_BY_CODE = {p.code: p for p in PLANS}

#: Plans a context may be put on by the self-serve flow. Enterprise, platform
#: and the grandfather plans are assigned by staff or by backfill only.
SELF_SERVE_CODES: tuple[str, ...] = tuple(p.code for p in PLANS if p.self_serve)


def spec(plan_code: str | None) -> PlanSpec | None:
    return _BY_CODE.get(plan_code or "")


def document(plan: PlanSpec, *, seats: int | None = None) -> dict[str, Any]:
    """The entitlement document a plan version holds."""
    limits = {k: plan.limits.get(k) for k in LIMIT_KEYS}
    if seats is not None:
        limits["seats"] = seats
    return {
        "features": sorted(plan.features),
        "allowances": sorted(plan.allowances),
        "limits": limits,
        "per_seat": plan.per_seat,
        "min_seats": plan.min_seats,
        "placeholder_price": plan.placeholder_price,
        **plan.extra,
    }


class PlanError(ValueError):
    """A plan document that would not be enforceable as written."""


def validate_document(doc: dict[str, Any]) -> dict[str, Any]:
    """Check a plan document before it is stored.

    Unknown features or allowances are refused rather than stored and silently
    ignored: a plan that claims to include something the engine cannot enforce
    is worse than a plan that refuses to be saved.
    """
    if not isinstance(doc, dict):
        raise PlanError("A plan document must be an object.")
    features = doc.get("features") or []
    allowances = doc.get("allowances") or []
    limits = doc.get("limits") or {}
    bad_features = [f for f in features if f not in registry.FEATURES]
    bad_allowances = [a for a in allowances if a not in registry.ALLOWANCES]
    if bad_features:
        raise PlanError(f"Unknown features: {sorted(bad_features)}")
    if bad_allowances:
        raise PlanError(f"Unknown allowances: {sorted(bad_allowances)}")
    if not isinstance(limits, dict):
        raise PlanError("limits must be an object.")
    bad_limits = [k for k in limits if k not in LIMIT_KEYS]
    if bad_limits:
        raise PlanError(f"Unknown limits: {sorted(bad_limits)}")
    for key, value in limits.items():
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise PlanError(f"limit {key} must be a non-negative whole number or null.")
    return {
        "features": sorted(set(features)),
        "allowances": sorted(set(allowances)),
        "limits": {k: limits.get(k) for k in LIMIT_KEYS},
        "per_seat": bool(doc.get("per_seat")),
        "min_seats": int(doc.get("min_seats") or 1),
        "placeholder_price": bool(doc.get("placeholder_price")),
    }


def seed(cur) -> dict[str, int]:
    """Upsert the starter catalogue. Idempotent, and never overwrites a price.

    The catalogue is editable data, so a second run must not undo a decision the
    platform team made in the console: an existing plan keeps its name and
    description refreshed, and its versions are left exactly as they are.
    """
    created_plans = 0
    created_versions = 0
    for plan in PLANS:
        cur.execute(
            """
            INSERT INTO plan_catalogue (plan_code, name, description, audience, status, self_serve, sort_order)
            VALUES (%s, %s, %s, %s, 'active', %s, %s)
            ON CONFLICT (plan_code) DO UPDATE
                SET name = EXCLUDED.name, description = EXCLUDED.description,
                    audience = EXCLUDED.audience, sort_order = EXCLUDED.sort_order,
                    updated_at = NOW()
            RETURNING id, (xmax = 0) AS inserted
            """,
            [plan.code, plan.name, plan.description, plan.audience, plan.self_serve, plan.sort_order],
        )
        row = cur.fetchone()
        plan_id = int(row["id"])
        created_plans += 1 if row["inserted"] else 0
        cur.execute("SELECT 1 AS x FROM plan_versions WHERE plan_id = %s LIMIT 1", [plan_id])
        if cur.fetchone():
            continue                      # a version exists: its terms are the console's business now
        cur.execute(
            """
            INSERT INTO plan_versions (plan_id, version, status, amount_paise, currency, billing_period,
                                       per_seat, min_seats, document, notes)
            VALUES (%s, 1, 'active', %s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            [plan_id, plan.amount_paise, plan.currency, plan.billing_period, plan.per_seat, plan.min_seats,
             _json(document(plan)), plan.notes],
        )
        created_versions += 1
    return {"plans": created_plans, "versions": created_versions}


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
