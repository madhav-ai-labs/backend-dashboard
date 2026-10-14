"""External LLM governance — configured is never the same as authorized.

Madhav.ai's default is that case data never leaves the deployment: judgment
text, drafts, evidence, documents and prompts go to the local model and nowhere
else. An external provider is built behind the same provider interface as the
local one, so the degradation ladder CAN use it — but only when every one of
these holds, checked on every call:

1. **The platform allows it at all.** `EXTERNAL_LLM_ENABLED` (off by default, and
   off in development and beta).
2. **A provider is configured** — URL, key and model. Configuration alone
   authorizes nothing.
3. **The organisation has explicitly authorized it**, in
   `organizations.metadata.external_llm`:

       {"enabled": true,
        "approved_providers": ["groq"],
        "allowed_data_classes": ["case_data"],
        "redaction_required": true,
        "audit_required": true,
        "approved_by": <user id>, "approved_at": "<iso time>"}

   and the configured provider is one it approved, for the class of data this
   call carries.

When a transfer does happen, redaction runs first (unless the organisation's
authorization explicitly says otherwise) and an `EXTERNAL_LLM_TRANSFER` audit
event records who, what class, which provider and a hash of what was sent — in
its own transaction, before the request leaves.

What never happens: the local model fails and the prompt quietly goes to an
external provider because one happens to be configured.

Matter content — the text of a matter's documents and what was extracted from
them — is its own data class, `matter_content`. An organisation that approved
`case_data` approved drafts and published case law leaving; it did not approve
its clients' documents leaving, and is not taken to have. `route()` decides
where a job that carries matter content may run, and the adapter asks it before
any external rung is offered (see "Matter content" below).
"""
from __future__ import annotations

import contextvars
import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from Backend.config import get_settings

CASE_DATA = "case_data"
CONFIDENTIAL = "confidential"
PRIVILEGED = "privileged"
#: The text of a matter's documents, and facts extracted from it.
MATTER_CONTENT = "matter_content"
EXTERNAL_DEPENDENCY = "external_llm"

#: What an operation declares about matter content (`Operation.matter_content`).
#: `none`: it never carries any. `local_only`: it does, and the task is done on
#: this deployment whatever anyone has approved. `policy`: it does, and where it
#: runs is `route()`'s decision.
MATTER_NONE = "none"
MATTER_LOCAL_ONLY = "local_only"
MATTER_BY_POLICY = "policy"
MATTER_DECLARATIONS: tuple[str, ...] = (MATTER_NONE, MATTER_LOCAL_ONLY, MATTER_BY_POLICY)

#: How a matter says its own content may be processed
#: (`workspace_matters.metadata.processing`). Absent means `policy`.
PROCESSING_MODES: tuple[str, ...] = (MATTER_BY_POLICY, MATTER_LOCAL_ONLY)

#: A resource's classification decides which data class governs sending it
#: outside this deployment. Before this map every transfer was declared
#: `case_data`, so an organization that allowed case data externally had
#: unknowingly allowed its privileged work product too.
_DATA_CLASS_BY_CLASSIFICATION = {
    "client_shareable": CASE_DATA,
    "internal": CASE_DATA,
    "confidential": CONFIDENTIAL,
    "privileged": PRIVILEGED,
    "highly_restricted": PRIVILEGED,
}

#: Never leaves this deployment, whatever an organization has approved.
#: Privileged work product and anything above it is not a policy choice.
NEVER_EXTERNAL: frozenset[str] = frozenset({PRIVILEGED})


def data_class_for(classification: str | None) -> str:
    """The data class governing content of this classification. Unknown
    classifications are treated as the most restrictive, so a new tier added
    later fails closed."""
    if classification is None:
        return CASE_DATA
    return _DATA_CLASS_BY_CLASSIFICATION.get(classification, PRIVILEGED)


def data_class_for_job(payload: dict | None) -> str:
    """The data class for the resource a job is working on.

    Resolved from the payload's own resource — never from a caller-supplied
    label. Work with no tenant resource is corpus work, which is published
    case law.
    """
    from Backend.authz import resources as res

    payload = payload or {}
    for key, resolver in (("artifact_uid", res.artifact), ("document_uid", res.document),
                          ("matter_uid", res.matter)):
        uid = payload.get(key)
        if not uid:
            continue
        try:
            target = resolver(uid)
        except Exception:                                   # pragma: no cover - resolver guards its own input
            target = None
        if target is None:
            continue
        worst = max([c for c in (target.classification, target.matter_classification) if c],
                    key=lambda c: _RANK.index(c) if c in _RANK else len(_RANK), default=None)
        return data_class_for(worst)
    return CASE_DATA


_RANK = ("client_shareable", "internal", "confidential", "privileged", "highly_restricted")


@dataclass
class ExternalStatus:
    platform_enabled: bool
    configured: bool
    authorized: bool
    provider: str | None
    reasons: list[str] = field(default_factory=list)
    redaction_required: bool = True
    allowed_data_classes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "platform_enabled": self.platform_enabled, "configured": self.configured,
            "authorized": self.authorized, "provider": self.provider, "reasons": self.reasons,
            "redaction_required": self.redaction_required, "allowed_data_classes": self.allowed_data_classes,
        }


def configured() -> bool:
    s = get_settings()
    return bool(s.llm_fallback_provider and s.llm_fallback_url and s.llm_fallback_api_key and s.llm_fallback_model)


def status(organization_id: int, *, data_class: str = CASE_DATA) -> ExternalStatus:
    from Backend.orchestration import control_plane

    s = get_settings()
    enabled = bool(getattr(s, "external_llm_enabled", False))
    is_configured = configured()
    provider = (s.llm_fallback_provider or "").strip().lower() or None
    auth = control_plane.external_llm_authorization(organization_id) if organization_id is not None else {}
    reasons: list[str] = []
    if not enabled:
        reasons.append("external models are disabled on this deployment")
    if not is_configured:
        reasons.append("no external provider is configured")
    if not auth.get("enabled"):
        reasons.append("this organisation has not authorized sending case data to an external model")
    approved = [str(p).lower() for p in auth.get("approved_providers") or []]
    if auth.get("enabled") and provider and provider not in approved:
        reasons.append(f"the configured provider '{provider}' is not one this organisation approved")
    allowed = [str(c) for c in auth.get("allowed_data_classes") or []]
    if data_class in NEVER_EXTERNAL:
        # Not a policy question: privileged work product stays in this deployment.
        reasons.append(f"{data_class.replace('_', ' ')} work product is never sent to an external model")
    if auth.get("enabled") and data_class not in allowed:
        reasons.append(f"this organisation has not allowed {data_class.replace('_', ' ')} to be sent externally")
    if auth.get("enabled") and not auth.get("approved_by"):
        reasons.append("the authorization record does not say who approved it")
    return ExternalStatus(
        platform_enabled=enabled, configured=is_configured, authorized=not reasons, provider=provider,
        reasons=reasons, redaction_required=auth.get("redaction_required", True) is not False,
        allowed_data_classes=allowed,
    )


def external_target(tenant):
    """The external rung of the model ladder for this tenant, or None."""
    if tenant is None:
        return None
    if not status(tenant.organization_id).authorized:
        return None
    from Backend.orchestration.contracts import DegradationLevel
    from Backend.orchestration.runtime import ModelTarget

    s = get_settings()
    return ModelTarget("external", str(s.llm_fallback_model), EXTERNAL_DEPENDENCY, DegradationLevel.FALLBACK_MODEL)


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")),
    ("phone", re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")),
    ("aadhaar", re.compile(r"(?<!\d)\d{4}\s?\d{4}\s?\d{4}(?!\d)")),
    ("pan", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("uuid", re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)),
    ("account_number", re.compile(r"(?i)\b(?:a/c|account)\s*(?:no\.?|number)?\s*[:#]?\s*\d{9,18}\b")),
]


def redact(text: str) -> tuple[str, dict[str, int]]:
    """Replace personal identifiers with typed placeholders. Returns (text, counts)."""
    counts: dict[str, int] = {}
    out = text or ""
    for name, pattern in _PATTERNS:
        out, n = pattern.subn(f"[REDACTED_{name.upper()}]", out)
        if n:
            counts[name] = n
    return out, counts


def prepare_transfer(tenant, system_prompt: str, user_prompt: str, *, operation: str | None,
                     job_id: int | None, data_class: str = CASE_DATA,
                     routing: "Routing | None" = None) -> tuple[str, str]:
    """Re-check authorization, redact, and audit — immediately before content leaves.

    Raises PermissionError when the transfer is not authorized, so a caller that
    reached here by mistake still sends nothing.

    `routing` is the decision for a job that carries matter content. It is
    checked again here, at the last moment, and every data class it names must
    be one the organisation allowed.
    """
    if routing is not None and routing.matter_content:
        if routing.local_only:
            raise PermissionError("This matter's content is not sent to an external model: "
                                  + "; ".join(routing.reasons))
        data_class = routing.data_class
    current = status(tenant.organization_id, data_class=data_class)
    if not current.authorized:
        raise PermissionError("External model transfer is not authorized: " + "; ".join(current.reasons))
    for extra in (routing.data_classes if routing is not None and routing.matter_content else ()):
        also = status(tenant.organization_id, data_class=extra)
        if not also.authorized:
            raise PermissionError("External model transfer is not authorized: " + "; ".join(also.reasons))
    counts: dict[str, int] = {}
    if current.redaction_required:
        system_prompt, c1 = redact(system_prompt)
        user_prompt, c2 = redact(user_prompt)
        counts = {k: c1.get(k, 0) + c2.get(k, 0) for k in set(c1) | set(c2)}

    from Backend.orchestration import audit
    from Backend.orchestration.contracts import AuditEventType

    digest = hashlib.sha256(f"{system_prompt}\x1f{user_prompt}".encode("utf-8")).hexdigest()
    metadata = {"operation": operation, "provider": current.provider, "model": get_settings().llm_fallback_model,
                "data_class": data_class, "redacted": current.redaction_required, "redactions": counts,
                "characters": len(system_prompt) + len(user_prompt), "content_sha256": digest}
    where: dict[str, Any] = {}
    if routing is not None and routing.matter_content:
        # Which matter's content left, and under which classes. Never the content.
        metadata["matter_content"] = True
        metadata["data_classes"] = list(routing.data_classes)
        metadata["task"] = routing.task
        where["matter_id"] = routing.matter_id
    written = audit.record(
        AuditEventType.EXTERNAL_LLM_TRANSFER, organization_id=tenant.organization_id, actor_id=tenant.user_id,
        resource_type="external_llm", resource_id=current.provider, job_id=job_id,
        metadata=metadata, **where,
    )
    if written is None:
        # audit_required: no audit record, no transfer.
        raise PermissionError("External model transfer refused: the audit event could not be written.")
    return system_prompt, user_prompt


# ---------------------------------------------------------------------------
# Matter content
# ---------------------------------------------------------------------------
#
# A prompt carries matter content when a `casespace.context.ContextPack` was
# rendered into it. Rendering leaves a marker on the job; from then on every
# model call that job makes is governed as matter content. The marker is set by
# the code that produced the text, not by the code that sends it, so a new
# caller cannot forget to say what it is carrying.

_loose_marker: contextvars.ContextVar[dict | None] = contextvars.ContextVar("matter_content", default=None)


def _current_job():
    try:
        from Backend.orchestration.runtime import current
    except Exception:  # pragma: no cover - orchestration unavailable
        return None
    return current()


def mark_matter_content(matter_id: int, task: str, *, classification: str | None,
                        local_only: bool = False) -> None:
    """Record that this job's prompts now carry one matter's content.

    Sticky, and only ever stricter: a later pack can add `local_only` or a
    higher classification, never remove one. A second matter is refused — a
    job works on one matter, and a prompt holding two is a leak between them.
    """
    ctx = _current_job()
    previous = getattr(ctx, "matter_content", None) if ctx is not None else _loose_marker.get()
    marker = {"matter_id": int(matter_id), "task": task, "classification": classification,
              "local_only": bool(local_only)}
    if previous:
        if int(previous["matter_id"]) != int(matter_id):
            from Backend.orchestration.contracts import OrchestrationError

            raise OrchestrationError("permission_denied",
                                     "A job reads one matter's content. This one already carries another matter's.")
        marker["local_only"] = marker["local_only"] or bool(previous.get("local_only"))
        marker["classification"] = max(
            [c for c in (classification, previous.get("classification")) if c] or [None],
            key=lambda c: _RANK.index(c) if c in _RANK else len(_RANK))
    if ctx is not None:
        ctx.matter_content = marker
    else:
        _loose_marker.set(marker)


def matter_marker(ctx=None) -> dict | None:
    """The marker on this job, or — outside a job — on this thread of work."""
    if ctx is not None:
        return getattr(ctx, "matter_content", None)
    return _loose_marker.get()


def clear_matter_marker() -> None:
    """Forget the out-of-job marker (suites, between cases)."""
    _loose_marker.set(None)


@dataclass(frozen=True)
class Routing:
    """Where a job's prompts may go, and why."""

    matter_content: bool
    local_only: bool
    data_classes: tuple[str, ...] = (CASE_DATA,)
    reasons: tuple[str, ...] = ()
    matter_id: int | None = None
    task: str | None = None

    @property
    def data_class(self) -> str:
        """The class the transfer is recorded under: the most specific one."""
        return self.data_classes[0]

    def as_dict(self) -> dict[str, Any]:
        return {"matter_content": self.matter_content, "local_only": self.local_only,
                "external_permitted": not self.local_only, "data_classes": list(self.data_classes),
                "reasons": list(self.reasons)}


def _matter_resource(payload: dict, marker: dict | None):
    """The matter a job works on: from the marker, else from its payload's own
    resource. Read from the database, never from a label the caller sent."""
    from Backend.authz import resources as res

    if marker and marker.get("matter_id") is not None:
        return res.matter(id=int(marker["matter_id"]))
    if payload.get("matter_uid"):
        return res.matter(payload["matter_uid"])
    for key, resolver in (("document_uid", res.document), ("artifact_uid", res.artifact)):
        if payload.get(key):
            target = resolver(payload[key])
            if target is not None and target.matter_id is not None:
                return res.matter(id=int(target.matter_id))
    return None


def route(tenant, payload: dict | None, *, operation=None, marker: dict | None = None) -> Routing:
    """Decide where a job may send its prompts.

    A job that carries no matter content is answered as before: its data class
    is its resource's, and `prepare_transfer` governs it. A job that does is
    local-only unless every one of these holds:

    * the task is not one that is always done here (`local_only`);
    * the matter, and everything rendered from it, is below privileged;
    * the matter is not marked for local processing only;
    * a person asked for it (never the platform acting for itself), and that
      person may export the matter's documents — sending them outside this
      deployment is an export;
    * the firm's policy allows external AI (`external_ai_allowed`, off unless
      an administrator turned it on);
    * the organisation authorized external use for `matter_content`, and for
      `confidential` too if that is what this is.

    The first reason found is not the only one reported: a lawyer told "not
    allowed" should be able to see everything that would have to change.
    """
    payload = payload or {}
    declared = getattr(operation, "matter_content", MATTER_NONE) or MATTER_NONE
    base = data_class_for_job(payload)
    if marker is None and declared == MATTER_NONE:
        return Routing(False, base in NEVER_EXTERNAL, (base,))

    matter = _matter_resource(payload, marker)
    if declared == MATTER_LOCAL_ONLY and marker is None and matter is None:
        # Private content with no matter behind it, in an operation that is
        # declared to stay here: what a person pasted or attached to a study
        # question. The decision is the same as it would be below; the reason
        # given is the one that is true of it.
        return Routing(True, True, (MATTER_CONTENT,), ("this is carried out only on this deployment",),
                       None, getattr(operation, "name", None))
    worst = max([c for c in ((marker or {}).get("classification"),
                             matter.classification if matter is not None else None) if c] or ["internal"],
                key=lambda c: _RANK.index(c) if c in _RANK else len(_RANK))
    base = max((base, data_class_for(worst)), key=(CASE_DATA, CONFIDENTIAL, PRIVILEGED).index)
    classes = (MATTER_CONTENT,) + ((base,) if base != CASE_DATA else ())
    task = (marker or {}).get("task") or getattr(operation, "name", None)
    reasons: list[str] = []

    if declared == MATTER_LOCAL_ONLY or (marker or {}).get("local_only"):
        reasons.append("this task is carried out only on this deployment")
    if base in NEVER_EXTERNAL:
        reasons.append("privileged material is never sent to an external model")
    if matter is None:
        # Content with no matter behind it cannot be governed, so it stays.
        reasons.append("the matter this content belongs to could not be identified")
    elif (matter.state or {}).get("processing") == MATTER_LOCAL_ONLY:
        reasons.append("this matter is marked for processing on this deployment only")

    if tenant is None or getattr(tenant, "system", False) or getattr(tenant, "user_id", None) is None:
        reasons.append("work the platform does on its own never sends a matter's content outside")
    elif matter is not None:
        from Backend.authz import engine, resources as res
        from Backend.orchestration import control_plane

        who = control_plane.principal_for(tenant)
        probe = res.in_matter(matter, "document", feature="documents")
        if not engine.authorize(who, "document.export", probe).allowed:
            reasons.append("you do not have permission to export this matter's documents")
        # A firm's own policy switch, which has always existed and defaults to
        # off. A Personal workspace has no policy document: its owner's
        # authorization (checked below) is the whole of its decision.
        if who.snapshot is not None and not who.snapshot.policy.get("external_ai_allowed", False):
            reasons.append("this organisation's policy does not allow external AI")

    org = getattr(tenant, "organization_id", None)
    if org is not None:
        seen = set(reasons)
        for data_class in classes:
            if data_class in NEVER_EXTERNAL:
                continue
            for reason in status(org, data_class=data_class).reasons:
                if reason not in seen:
                    seen.add(reason)
                    reasons.append(reason)
    return Routing(True, bool(reasons), classes, tuple(reasons),
                   matter.id if matter is not None else None, task)
