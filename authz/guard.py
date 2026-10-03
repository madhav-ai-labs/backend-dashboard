"""The enforcement API features call.

    require("draft.edit", resources.artifact(uid))          -> Resource or AccessDenied
    require_capability("member.manage")                     -> Decision or AccessDenied
    scope("document", "view", "d")                          -> (sql, params)
    matter_or_404(uid) / document_or_404(uid, "download") ...

`AccessDenied` becomes a uniform "not found" for resources — an inaccessible
resource and a missing one look identical, so ids cannot be probed — and a
plain 403 for capabilities, whose existence is not secret. Neither response
carries the internal reason; the audit stream does.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import audit as authz_audit, engine, resources
from Backend.authz.engine import Decision
from Backend.authz.principal import Principal, current_principal
from Backend.authz.resources import Resource


class AccessDenied(Exception):
    """Authorization refused. `not_found` decides the public shape of the refusal."""

    def __init__(self, decision: Decision, *, not_found: bool = True):
        super().__init__(decision.reason)
        self.decision = decision
        self.not_found = not_found

    @property
    def status_code(self) -> int:
        return 404 if self.not_found else 403

    @property
    def public_detail(self) -> str:
        return "Not found." if self.not_found else "You do not have permission to do that."


def principal() -> Principal:
    return current_principal()


def check(action: str, resource: Resource | None, who: Principal | None = None) -> Decision:
    return engine.authorize(who or current_principal(), action, resource)


def require(action: str, resource: Resource | None, *, who: Principal | None = None,
            not_found: bool = True, audit_metadata: dict | None = None) -> Resource:
    p = who or current_principal()
    decision = engine.authorize(p, action, resource)
    authz_audit.decision(p, decision, metadata=audit_metadata)
    if not decision.allowed:
        if not_found and resource is not None and not action.endswith(".view"):
            # Someone who can see the resource already knows it exists: a plain
            # "not allowed" is honest and leaks nothing.
            rtype = action.partition(".")[0]
            if engine.authorize(p, f"{rtype}.view", resource).allowed:
                not_found = False
        raise AccessDenied(decision, not_found=not_found)
    return resource  # type: ignore[return-value]


def require_any(actions: tuple[str, ...], resource: Resource | None, *, who: Principal | None = None,
                not_found: bool = True) -> Resource:
    """Allowed if any one of `actions` is (e.g. an AI review needs review OR suggest)."""
    p = who or current_principal()
    decisions = [engine.authorize(p, a, resource) for a in actions]
    allowed = next((d for d in decisions if d.allowed), None)
    if allowed is None:
        authz_audit.decision(p, decisions[0])
        raise AccessDenied(decisions[0], not_found=not_found)
    authz_audit.decision(p, allowed)
    return resource  # type: ignore[return-value]


def require_in_context(resource_type: str, verb: str, *, feature: str | None = None,
                       who: Principal | None = None) -> None:
    """A verb on work that is not stored anywhere yet (text the caller sent):
    allowed if the caller could do it to their own item in this context —
    their profile grants the verb and the organization's policy permits it."""
    p = who or current_principal()
    if p.org_id is None:
        raise AccessDenied(Decision(False, f"{resource_type}.{verb}", "CONTEXT_MISMATCH"), not_found=False)
    require(f"{resource_type}.{verb}",
            resources.in_context(p.org_id, resource_type, feature=feature, creator=p.user_id),
            who=p, not_found=False)


def require_active_principal(who: Principal | None = None) -> Principal:
    """May this caller work in its context at all?

    The check for paths with no resource row of their own — corpus search, the
    AI surfaces, the public-corpus diagnostics. Without it those paths answer
    to the session cookie alone, so a suspended seat, a lapsed membership or
    (once the commercial layer lands) an expired plan still reaches the model.
    """
    p = who or current_principal()
    decision = engine.principal_state(p)
    if not decision.allowed:
        authz_audit.decision(p, decision)
        raise AccessDenied(decision, not_found=False)
    return p


def require_capability(capability: str, *, who: Principal | None = None,
                       audit_metadata: dict | None = None) -> Decision:
    p = who or current_principal()
    decision = engine.authorize_capability(p, capability)
    if not decision.allowed:
        authz_audit.decision(p, decision, metadata=audit_metadata)
        raise AccessDenied(decision, not_found=False)
    return decision


def allowed_capability(capability: str, who: Principal | None = None) -> bool:
    return engine.authorize_capability(who or current_principal(), capability).allowed


def scope(resource_type: str, verb: str, alias: str, who: Principal | None = None) -> tuple[str, list[Any]]:
    return engine.scope_sql(who or current_principal(), resource_type, verb, alias)


def visible_matters(verb: str = "view", who: Principal | None = None) -> list[int] | None:
    return engine.visible_matter_ids(who or current_principal(), verb)


# -- resolve-and-require shortcuts -------------------------------------------

def matter_or_404(uid: str, verb: str = "view") -> Resource:
    return require(f"matter.{verb}", resources.matter(uid))


def section_or_404(matter_uid: str, section: str, verb: str = "view") -> Resource:
    matter = resources.matter(matter_uid)
    target = resources.section(matter, section) if matter else None
    return require(f"section.{verb}", target)


def document_or_404(uid: str, verb: str = "view") -> Resource:
    return require(f"document.{verb}", resources.document(uid))


def artifact_or_404(uid: str, verb: str = "view") -> Resource:
    return require(f"artifact.{verb}", resources.artifact(uid))


def session_or_404(uid: str, verb: str = "view") -> Resource:
    return require(f"session.{verb}", resources.session(uid))


def event_or_404(uid: str, verb: str = "view") -> Resource:
    return require(f"event.{verb}", resources.event(uid))


def create_in(resource_type: str, matter_uid: str | None, *, feature: str | None = None) -> Resource | None:
    """Authorize creating a `resource_type` in a matter (or in the context when
    no matter is given). Returns the matter resource, or None for context-level."""
    p = current_principal()
    if matter_uid:
        matter = resources.matter(matter_uid)
        target = resources.in_matter(matter, resource_type, feature=feature) if matter else None
        require(f"{resource_type}.create", target, who=p)
        return matter
    org_id = p.org_id
    if org_id is None:
        raise AccessDenied(Decision(False, f"{resource_type}.create", "CONTEXT_MISMATCH"))
    require(f"{resource_type}.create",
            resources.in_context(org_id, resource_type, feature=feature, creator=p.user_id), who=p)
    return None
