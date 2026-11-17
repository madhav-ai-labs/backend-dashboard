"""Reconciling the catalogue with the deployment, and recording what staff decide.

    service.reconcile()                 every capability, its state and why
    service.effective("study.answers")  one state
    service.sync()                      project the catalogue into the tables
    service.set_state(actor, key, …)    an administrator's restriction

## What this does and does not decide

It **reports**. It is not an authorization layer and not an entitlement layer,
and the difference is deliberate.

Whether a person may do a thing is the engine's answer, from the capability key
spaces in `authz/registry.py`. Whether a workspace is entitled to a surface is
the allowance axis, enforced per tenant inside the engine and in the plan
catalogue. Both of those are transactional, tested and already in place.

This registry answers a third question nobody could answer before: *does this
part of the product work on this deployment, and if not, why not.* Putting a
fourth gate in front of a working product — one whose source is a row an
administrator can mistype — would be a new way to take the product down, not a
new safeguard.

So there is no hidden kill switch here. `set_state` records deprecation and
retirement freely, and it accepts `disabled_by_policy` **only where a real,
enforced control exists to carry it** — the allowance in the plan catalogue, or
a configuration switch. Where neither does, the call is refused and says what
would be needed. A control that appeared to switch something off and did not
would be worse than no control, and this is the one place where that
temptation is strongest.
"""
from __future__ import annotations

import importlib.util
import logging
from typing import Any

from Backend.authz import registry as authz_registry
from Backend.db import as_jsonb, column_exists, db_cursor, fetch_all, table_exists
from Backend.governance import sensitive
from Backend.product import catalog

log = logging.getLogger(__name__)

#: Reconciliation reads the same handful of tables and modules for every
#: capability, and a Command Center page asks for all of them at once. The
#: cache lives for one call, not across requests: a dependency that just came
#: back up must not be reported down because a snapshot was taken a minute ago.
_EvidenceCache = dict[str, bool]


class RegistryError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def available() -> bool:
    """Whether the registry's own tables are present.

    Without `platform_registry.sql` there is no administrative overlay and no
    flags, and reconciliation still works: the catalogue and its evidence are
    read from the code and from the running process. So the registry reports
    the truth about the deployment either way; what it loses is the ability to
    record a decision about it.
    """
    return table_exists("capability_registry")


# ---------------------------------------------------------------------------
# Evidence
# ---------------------------------------------------------------------------

def _module_present(name: str) -> bool:
    """Whether a module could be imported, without importing it.

    `find_spec` locates without executing. Importing for a liveness check
    would run module-level code — connections, model loads, router
    registration — as a side effect of drawing a status page, which is the kind
    of thing that turns a diagnostic into an outage.
    """
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _config_on(name: str) -> bool:
    try:
        from Backend.config import get_settings

        return bool(getattr(get_settings(), name, False))
    except Exception:  # noqa: BLE001 - a status page must not fail on settings
        return False


def _dependency_states() -> dict[str, str]:
    """Every dependency's last measured state, from the durable record first.

    Three sources, in order of how much they can be trusted about *now*:
    the in-process health registry (freshest), `dependency_health` (durable,
    survives a restart, written by whichever process last probed), and nothing.

    A name with no record anywhere is deliberately **absent** from this mapping
    rather than defaulting to up. `HealthRegistry.state()` answers `available`
    for a dependency it has never heard of, which is the right default for a
    request that must not be blocked by a missing probe and exactly the wrong
    one here: a registry that says drafting works because nobody ever checked
    the model would be the first thing to mislead somebody.

    Nothing is probed from here. A probe runs on its own schedule, and probing
    Postgres, the model, storage and the PDF renderer once per capability per
    page view would make a status screen the heaviest thing in the system.
    `GET /orchestration/health/probe` is what measures them.
    """
    states: dict[str, str] = {}
    try:
        for row in fetch_all("SELECT dependency, state FROM dependency_health"):
            states[str(row["dependency"])] = str(row["state"])
    except Exception:  # noqa: BLE001 - the table may not exist yet
        pass
    try:
        from Backend.orchestration.health import get_health

        for row in get_health().snapshot():
            states[str(row["dependency"])] = str(row["state"])
    except Exception:  # noqa: BLE001
        pass
    return states


#: Facts that do not change inside a running process without a deployment or a
#: hand-applied schema file: whether a module exists, whether a table or column
#: exists, whether an allowance is in the vocabulary, whether a configuration
#: switch is on. Cached for a minute because `GET /registry/offered` is called
#: on page load by every signed-in client, and without this each call would
#: cost a `find_spec` walk and a catalogue query per piece of evidence.
#:
#: Dependency states are deliberately NOT cached here: a model that just came
#: back up must not be reported down for another minute, and they cost one
#: query for all of them.
_FACT_TTL_SECONDS = 60.0
_FACTS: dict[str, tuple[float, bool]] = {}


def forget_facts() -> None:
    """Drop the cached facts. Called after a schema file is applied, and by the
    test suite, which creates and drops tables inside one process."""
    _FACTS.clear()


def _fact(key: str, measure) -> bool:
    import time

    now = time.monotonic()
    found = _FACTS.get(key)
    if found is not None and now - found[0] < _FACT_TTL_SECONDS:
        return found[1]
    value = bool(measure())
    _FACTS[key] = (now, value)
    return value


def _present(item: catalog.Evidence, cache: _EvidenceCache,
             dependencies: dict[str, str]) -> bool:
    key = str(item)
    if key in cache:
        return cache[key]
    kind, name = item.kind, item.name
    if kind == "dependency":
        # Degraded still works, and saying otherwise would turn every slow
        # afternoon into an outage on this screen.
        found = dependencies.get(name) in ("available", "degraded")
        cache[key] = found
        return found
    found = _fact(key, lambda: _measure(kind, name))
    cache[key] = found
    return found


def _measure(kind: str, name: str) -> bool:
    if kind == "module":
        found = _module_present(name)
    elif kind == "table":
        found = table_exists(name)
    elif kind == "column":
        head, _, tail = name.partition(".")
        found = bool(tail) and column_exists(head, tail)
    elif kind == "allowance":
        found = name in authz_registry.ALLOWANCES
    elif kind == "config":
        found = _config_on(name)
    else:
        # An evidence kind nobody taught this module about proves nothing.
        # Failing closed here means a typo reads as unbuilt, not as working.
        found = False
    return found


_SCHEMA_DIR = "schema"
_SCHEMA_INDEX: dict[str, str] | None = None


def _schema_index() -> dict[str, str]:
    """Table name -> the schema file that creates it.

    `Backend/schema/*.sql` are hand-applied and there is no migration runner,
    so the commonest reason a table is missing is that nobody has applied its
    file yet. Working out *which* file is the difference between "not
    implemented" and a one-line instruction, and it is derivable, so it is
    derived rather than written into each catalogue entry.
    """
    global _SCHEMA_INDEX
    if _SCHEMA_INDEX is not None:
        return _SCHEMA_INDEX
    import re
    from pathlib import Path

    index: dict[str, str] = {}
    folder = Path(__file__).resolve().parents[1] / _SCHEMA_DIR
    try:
        for path in sorted(folder.glob("*.sql")):
            text = path.read_text(encoding="utf-8", errors="replace")
            for match in re.finditer(r"CREATE TABLE IF NOT EXISTS\s+([a-z_][a-z0-9_]*)", text,
                                     re.IGNORECASE):
                index.setdefault(match.group(1).lower(), f"schema/{path.name}")
    except OSError:  # pragma: no cover - a deployment without the folder
        pass
    _SCHEMA_INDEX = index
    return index


def _why_missing(item: catalog.Evidence, dependencies: dict[str, str]) -> str:
    """The missing evidence, said precisely enough to act on.

    "Not measured" and "unavailable" are different problems with different
    first steps, and a reader told only "unavailable" goes looking for an
    outage that is not there. The same goes for a missing table: an unapplied
    schema file and an unbuilt feature look identical from here unless the
    answer names the file.
    """
    if item.kind == "dependency":
        if item.name not in dependencies:
            return f"{item} (not measured)"
        return f"{item} ({dependencies[item.name]})"
    if item.kind in ("table", "column"):
        table = item.name.partition(".")[0] if item.kind == "column" else item.name
        found = _schema_index().get(table.lower())
        if found:
            return f"{item} ({found} not applied)"
        return f"{item} (no schema file creates it)"
    return str(item)


def _evidence_state(evidence: tuple[catalog.Evidence, ...], cache: _EvidenceCache,
                    dependencies: dict[str, str]) -> tuple[str, list[str]]:
    """What the evidence supports, and which pieces of it were missing.

    An entry with no evidence at all is how an honestly unbuilt capability is
    written: there is nothing to check, so this returns `available` and
    `declared` alone decides, through `least`.
    """
    absent = [item for item in evidence if not _present(item, cache, dependencies)]
    if not absent:
        return "available", []
    state = catalog.least(*[catalog.ABSENCE.get(item.kind, "not_implemented") for item in absent])
    return state, [_why_missing(item, dependencies) for item in absent]


# ---------------------------------------------------------------------------
# The administrative overlay
# ---------------------------------------------------------------------------

def _overlay() -> dict[str, dict[str, Any]]:
    """What an administrator has decided, per capability key. Empty when the
    registry's tables are absent, which leaves the catalogue governing."""
    if not available():
        return {}
    rows = fetch_all(
        "SELECT key, admin_state, state_reason, state_changed_at, capability_uid::text AS uid "
        "FROM capability_registry")
    return {r["key"]: r for r in rows}


def restriction_path(entry: catalog.Capability) -> str:
    """How a platform-wide restriction on this capability would actually take
    effect — which is to say, whether it can.

    * `plan_catalogue` — the capability names an allowance, and removing that
      allowance from a plan version is enforced per tenant by the engine. That
      control exists, is tested, and belongs to `platform.commercial.manage`.
    * `configuration` — the capability names a configuration switch, and
      turning it off is enforced wherever that switch is read.
    * `none` — there is no enforced off switch. The registry says so rather
      than offering one.
    """
    kinds = {item.kind for item in entry.evidence}
    if "allowance" in kinds:
        return "plan_catalogue"
    if "config" in kinds:
        return "configuration"
    return "none"


# ---------------------------------------------------------------------------
# Reconciliation
# ---------------------------------------------------------------------------

def reconcile() -> dict[str, dict[str, Any]]:
    """Every capability, with the three inputs and the one answer.

    Dependencies are resolved in order, so a capability whose dependency is
    down reports `temporarily_unavailable` rather than `available`. The
    resolved state of a dependency is what counts, not its declaration: that is
    how "drafting works" stops being said while the model it drafts with is
    unreachable.
    """
    cache: _EvidenceCache = {}
    dependencies = _dependency_states()
    overlay = _overlay()
    out: dict[str, dict[str, Any]] = {}

    try:
        order = catalog.dependency_order()
    except ValueError as exc:  # a cycle in the hand-written catalogue
        log.error("product catalogue has a dependency cycle: %s", exc)
        order = [c.key for c in catalog.CAPABILITIES]

    for key in order:
        entry = catalog.CAPABILITY_BY_KEY.get(key)
        if entry is None:
            continue
        evidence_state, missing = _evidence_state(entry.evidence, cache, dependencies)
        row = overlay.get(key) or {}
        admin_state = row.get("admin_state") or "available"

        blocked_by: list[str] = []
        dependency_state = "available"
        for need in entry.depends_on:
            resolved = out.get(need)
            if resolved is None:
                # Named a capability the catalogue does not list. Reported,
                # not ignored: a dependency that cannot be checked is a gap in
                # the registry itself.
                blocked_by.append(need)
                dependency_state = catalog.least(dependency_state, "not_implemented")
                continue
            if catalog.rank(resolved["state"]) < catalog.rank("deprecated"):
                blocked_by.append(need)
                dependency_state = catalog.least(dependency_state, resolved["state"])

        state = catalog.least(entry.declared, evidence_state, admin_state, dependency_state)
        out[key] = {
            "key": key,
            "name": entry.name,
            "product": entry.product,
            "domains": list(entry.domains),
            "summary": entry.summary,
            "state": state,
            "declared_state": entry.declared,
            "evidence_state": evidence_state,
            "admin_state": admin_state,
            "dependency_state": dependency_state,
            "missing_evidence": missing,
            "blocked_by": blocked_by,
            "depends_on": list(entry.depends_on),
            "evidence": [str(item) for item in entry.evidence],
            "restriction_path": restriction_path(entry),
            "note": entry.note,
            "state_reason": row.get("state_reason"),
            "state_changed_at": row.get("state_changed_at"),
            "uid": row.get("uid"),
            "recorded": bool(row),
        }
    return out


def effective(key: str) -> str:
    """One capability's state. Unknown keys are `not_implemented`, never
    available: asking about something the catalogue does not list must not come
    back sounding like a yes."""
    return reconcile().get(key, {}).get("state", "not_implemented")


def is_available(key: str) -> bool:
    return catalog.rank(effective(key)) >= catalog.rank("deprecated")


def domain_states() -> dict[str, dict[str, Any]]:
    """The four ecosystems, each with its own evidence resolved."""
    cache: _EvidenceCache = {}
    dependencies = _dependency_states()
    by_domain = reconcile()
    out: dict[str, dict[str, Any]] = {}
    for domain in catalog.DOMAINS:
        evidence_state, missing = _evidence_state(domain.evidence, cache, dependencies)
        state = catalog.least(domain.declared, evidence_state)
        counts: dict[str, int] = {}
        for row in by_domain.values():
            if domain.key in row["domains"]:
                counts[row["state"]] = counts.get(row["state"], 0) + 1
        out[domain.key] = {
            "key": domain.key, "name": domain.name, "summary": domain.summary,
            "state": state, "declared_state": domain.declared,
            "evidence_state": evidence_state, "missing_evidence": missing,
            "note": domain.note, "order": domain.order,
            "capability_states": counts,
        }
    return out


def persona_states() -> list[dict[str, Any]]:
    """Personas, with `status` derived from their ecosystem rather than stored.

    A persona in an unbuilt ecosystem is `planned`, and nobody has to remember
    to change a second field when the ecosystem is built.
    """
    domains = domain_states()
    out = []
    for persona in sorted(catalog.PERSONAS, key=lambda p: p.order):
        domain = domains.get(persona.domain) or {}
        supported = catalog.rank(domain.get("state")) >= catalog.rank("deprecated")
        out.append({"key": persona.key, "name": persona.name, "summary": persona.summary,
                    "domain": persona.domain, "domain_name": domain.get("name"),
                    "status": "supported" if supported else "planned"})
    return out


def product_states() -> list[dict[str, Any]]:
    by_key = reconcile()
    out = []
    for product in sorted(catalog.PRODUCTS, key=lambda p: p.order):
        rows = [r for r in by_key.values() if r["product"] == product.key]
        counts: dict[str, int] = {}
        for row in rows:
            counts[row["state"]] = counts.get(row["state"], 0) + 1
        # A product is as available as its *most* available capability: a
        # surface with one working feature and three unbuilt ones is open, and
        # saying otherwise would hide a product people are using.
        state = max([r["state"] for r in rows], key=catalog.rank, default="not_implemented")
        out.append({"key": product.key, "name": product.name, "summary": product.summary,
                    "audience": product.audience, "domains": list(product.domains),
                    "state": state, "capability_count": len(rows),
                    "capability_states": counts})
    return out


def summary() -> dict[str, Any]:
    """What the Command Center's registry landing needs in one call."""
    rows = reconcile()
    counts: dict[str, int] = {}
    for row in rows.values():
        counts[row["state"]] = counts.get(row["state"], 0) + 1
    return {
        "recorded": available(),
        "capabilities": len(rows),
        "states": counts,
        "states_vocabulary": list(catalog.STATES),
        "unavailable": sorted(
            [{"key": r["key"], "name": r["name"], "state": r["state"],
              "missing_evidence": r["missing_evidence"], "note": r["note"]}
             for r in rows.values() if catalog.rank(r["state"]) < catalog.rank("deprecated")],
            key=lambda r: r["key"]),
        "domains": sorted(domain_states().values(), key=lambda d: d["order"]),
        "products": product_states(),
    }


# ---------------------------------------------------------------------------
# Projecting the catalogue into the tables
# ---------------------------------------------------------------------------

def sync(*, actor_id: int | None = None) -> dict[str, Any]:
    """Make the tables match the catalogue, without touching any decision.

    Idempotent, and run both on demand and as a maintenance step so a
    deployment converges without anyone pressing a button.

    Two rules:

    * **A decision is never overwritten.** `admin_state`, its reason and who
      made it are an administrator's, and a code deployment does not get to
      reset them.
    * **Nothing is deleted.** A catalogue entry that disappears sets
      `in_catalog = FALSE`, so a capability that existed and was withdrawn
      stays answerable — with its decisions and its history intact.
    """
    if not available():
        raise RegistryError("not_configured",
                            "The product registry tables are not installed on this deployment.",
                            status=501)
    counts = {"products": 0, "domains": 0, "personas": 0, "capabilities": 0,
              "dependencies": 0, "withdrawn": 0}
    personas = persona_states()

    with db_cursor(commit=True) as cur:
        for product in catalog.PRODUCTS:
            cur.execute(
                """
                INSERT INTO products (key, name, summary, audience, sort_order, in_catalog, synced_at)
                VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    name = EXCLUDED.name, summary = EXCLUDED.summary,
                    audience = EXCLUDED.audience, sort_order = EXCLUDED.sort_order,
                    in_catalog = TRUE, synced_at = NOW()
                """,
                [product.key, product.name, product.summary, product.audience, product.order],
            )
            counts["products"] += 1
            for domain_key in product.domains:
                cur.execute(
                    "INSERT INTO product_domains (product_key, domain_key) VALUES (%s, %s) "
                    "ON CONFLICT DO NOTHING",
                    [product.key, domain_key],
                )

        for domain in catalog.DOMAINS:
            cur.execute(
                """
                INSERT INTO professional_domains (key, name, summary, sort_order, in_catalog, synced_at)
                VALUES (%s, %s, %s, %s, TRUE, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    name = EXCLUDED.name, summary = EXCLUDED.summary,
                    sort_order = EXCLUDED.sort_order, in_catalog = TRUE, synced_at = NOW()
                """,
                [domain.key, domain.name, domain.summary, domain.order],
            )
            counts["domains"] += 1

        for persona in personas:
            source = catalog.PERSONA_BY_KEY[persona["key"]]
            cur.execute(
                """
                INSERT INTO personas (key, name, summary, domain_key, status, sort_order,
                                      in_catalog, synced_at)
                VALUES (%s, %s, %s, %s, %s, %s, TRUE, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    name = EXCLUDED.name, summary = EXCLUDED.summary,
                    domain_key = EXCLUDED.domain_key, status = EXCLUDED.status,
                    sort_order = EXCLUDED.sort_order, in_catalog = TRUE, synced_at = NOW()
                """,
                [persona["key"], persona["name"], persona["summary"], persona["domain"],
                 persona["status"], source.order],
            )
            counts["personas"] += 1

        for entry in catalog.CAPABILITIES:
            cur.execute(
                """
                INSERT INTO capability_registry
                    (key, name, summary, product_key, domains, declared_state, evidence,
                     notes, in_catalog, synced_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s, TRUE, NOW())
                ON CONFLICT (key) DO UPDATE SET
                    name = EXCLUDED.name, summary = EXCLUDED.summary,
                    product_key = EXCLUDED.product_key, domains = EXCLUDED.domains,
                    declared_state = EXCLUDED.declared_state, evidence = EXCLUDED.evidence,
                    notes = EXCLUDED.notes, in_catalog = TRUE, synced_at = NOW()
                """,
                [entry.key, entry.name, entry.summary, entry.product, list(entry.domains),
                 entry.declared, as_jsonb([str(item) for item in entry.evidence]), entry.note],
            )
            counts["capabilities"] += 1
            for need in entry.depends_on:
                cur.execute(
                    "INSERT INTO capability_dependencies (capability_key, depends_on_key) "
                    "VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [entry.key, need],
                )
                counts["dependencies"] += 1

        # Withdrawn entries: marked, never removed.
        keys = [c.key for c in catalog.CAPABILITIES]
        cur.execute(
            "UPDATE capability_registry SET in_catalog = FALSE "
            "WHERE in_catalog AND NOT (key = ANY(%s)) RETURNING key",
            [keys],
        )
        counts["withdrawn"] = len(cur.fetchall() or [])
        cur.execute("UPDATE products SET in_catalog = FALSE WHERE in_catalog AND NOT (key = ANY(%s))",
                    [[p.key for p in catalog.PRODUCTS]])
        cur.execute("UPDATE professional_domains SET in_catalog = FALSE "
                    "WHERE in_catalog AND NOT (key = ANY(%s))", [[d.key for d in catalog.DOMAINS]])
        cur.execute("UPDATE personas SET in_catalog = FALSE WHERE in_catalog AND NOT (key = ANY(%s))",
                    [[p.key for p in catalog.PERSONAS]])
        cur.execute(
            "DELETE FROM capability_dependencies WHERE NOT (capability_key = ANY(%s))", [keys])

        if actor_id is not None:
            _audit(cur, "PLATFORM_REGISTRY_SYNCED", actor_id, None,
                   {"counts": counts})
    return counts


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

def _audit(cur, event: str, actor_id: int | None, key: str | None,
           metadata: dict[str, Any]) -> None:
    """Best effort, in the caller's transaction. The change and its audit row
    commit together or not at all; a failure to audit does not silently drop
    the change, it rolls the whole thing back."""
    from Backend.authz.contexts import platform_context_id
    from Backend.orchestration import audit

    audit.write(cur, event, organization_id=platform_context_id(), actor_id=actor_id,
                resource_type="capability" if key else "registry", resource_id=key,
                metadata=metadata)


def set_state(actor, key: str, *, admin_state: str, reason: str) -> dict[str, Any]:
    """Record an administrator's decision about one capability.

    Refuses `disabled_by_policy` where nothing would enforce it. See the module
    docstring: the registry does not pretend to hold a switch it does not have.
    """
    # The permission first: which schema files a deployment is missing is not
    # something an unauthorized caller should learn from a 501.
    sensitive.gate(actor, "platform.registry.manage")
    if not available():
        raise RegistryError("not_configured",
                            "The product registry tables are not installed on this deployment.",
                            status=501)
    entry = catalog.CAPABILITY_BY_KEY.get(key)
    if entry is None:
        raise RegistryError("not_found", "No such capability.", status=404)
    if admin_state not in catalog.ADMIN_STATES:
        raise RegistryError(
            "invalid",
            "A capability's state may be set to available, disabled_by_policy, deprecated or "
            "retired. Whether something is implemented is a fact about the code, not a setting.")
    reason = (reason or "").strip()
    if admin_state != "available" and len(reason) < 10:
        raise RegistryError("invalid", "Say why in at least 10 characters.")

    path = restriction_path(entry)
    if admin_state == "disabled_by_policy" and path == "none":
        raise RegistryError(
            "no_enforcement",
            f"There is no enforced way to switch {entry.name} off for customers, so this "
            "registry will not claim one. It would need either an allowance in the plan "
            "catalogue or a configuration switch, and it has neither.",
            status=409)

    before = reconcile().get(key, {})
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE capability_registry
               SET admin_state = %s,
                   state_reason = NULLIF(%s, ''),
                   state_changed_by = %s,
                   state_changed_at = NOW()
             WHERE key = %s
            RETURNING capability_uid::text AS uid, admin_state
            """,
            [admin_state, reason, actor.user_id, key],
        )
        row = cur.fetchone()
        if row is None:
            raise RegistryError(
                "not_synced",
                "That capability is in the catalogue but not yet in the registry tables. "
                "Run a registry sync first.", status=409)
        cur.execute(
            "INSERT INTO capability_state_events (capability_key, from_state, to_state, reason, actor_id) "
            "VALUES (%s, %s, %s, NULLIF(%s, ''), %s)",
            [key, before.get("admin_state"), admin_state, reason, actor.user_id],
        )
        _audit(cur, "PLATFORM_CAPABILITY_STATE_CHANGED", actor.user_id, key,
               {"from": before.get("admin_state"), "to": admin_state,
                "effective_before": before.get("state"), "enforced_by": path})

    after = reconcile().get(key, {})
    return {
        "key": key, "admin_state": admin_state, "state": after.get("state"),
        "was": before.get("state"), "enforced_by": path,
        "enforcement_note": _ENFORCEMENT_NOTES.get(path, ""),
    }


_ENFORCEMENT_NOTES: dict[str, str] = {
    "plan_catalogue":
        "Enforced per workspace by the allowance this capability names. Removing that allowance "
        "from a plan version is what actually withdraws it; this row records the decision and "
        "what the Command Center reports.",
    "configuration":
        "Enforced wherever the configuration switch this capability names is read. This row "
        "records the decision and what the Command Center reports.",
    "none": "",
}


def history(key: str, *, limit: int = 50) -> list[dict[str, Any]]:
    if not available() or not table_exists("capability_state_events"):
        return []
    return fetch_all(
        "SELECT e.from_state, e.to_state, e.reason, e.created_at, u.email AS actor "
        "FROM capability_state_events e LEFT JOIN app_users u ON u.id = e.actor_id "
        "WHERE e.capability_key = %s ORDER BY e.id DESC LIMIT %s",
        [key, max(1, min(limit, 200))])


def detail(key: str) -> dict[str, Any] | None:
    row = reconcile().get(key)
    if row is None:
        return None
    return {**row, "history": history(key),
            "enforcement_note": _ENFORCEMENT_NOTES.get(row["restriction_path"], "")}


def listing(*, product: str | None = None, domain: str | None = None,
            state: str | None = None, unavailable_only: bool = False) -> list[dict[str, Any]]:
    rows = list(reconcile().values())
    if product:
        rows = [r for r in rows if r["product"] == product]
    if domain:
        rows = [r for r in rows if domain in r["domains"]]
    if state:
        rows = [r for r in rows if r["state"] == state]
    if unavailable_only:
        rows = [r for r in rows if catalog.rank(r["state"]) < catalog.rank("deprecated")]
    return sorted(rows, key=lambda r: (r["product"], r["key"]))


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------

def converge() -> dict[str, Any]:
    """The maintenance step. Syncs when the tables are there, says so when not.

    Housekeeping, not enforcement: nothing becomes permitted or forbidden
    because this ran, and nothing breaks because it did not. Reconciliation
    reads the code and the deployment live, so a registry that was never synced
    still reports the truth — it simply has no rows to hang a decision on.
    """
    if not available():
        return {"synced": False, "reason": "registry tables absent"}
    try:
        return {"synced": True, **sync()}
    except Exception as exc:  # noqa: BLE001
        # The maintenance summary is reachable through the operations API, so
        # what is returned here is a class name and nothing more. The repository
        # rule is that a failure carries a reference and not a reason: the
        # exception's own text can name a table, a column or a value, and the
        # place for it is the log.
        log.warning("registry sync skipped: %s: %s", type(exc).__name__, exc, exc_info=exc)
        return {"synced": False, "error": type(exc).__name__}
