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
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

from Backend.config import get_settings

CASE_DATA = "case_data"
CONFIDENTIAL = "confidential"
PRIVILEGED = "privileged"
EXTERNAL_DEPENDENCY = "external_llm"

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
                     job_id: int | None, data_class: str = CASE_DATA) -> tuple[str, str]:
    """Re-check authorization, redact, and audit — immediately before content leaves.

    Raises PermissionError when the transfer is not authorized, so a caller that
    reached here by mistake still sends nothing.
    """
    current = status(tenant.organization_id, data_class=data_class)
    if not current.authorized:
        raise PermissionError("External model transfer is not authorized: " + "; ".join(current.reasons))
    counts: dict[str, int] = {}
    if current.redaction_required:
        system_prompt, c1 = redact(system_prompt)
        user_prompt, c2 = redact(user_prompt)
        counts = {k: c1.get(k, 0) + c2.get(k, 0) for k in set(c1) | set(c2)}

    from Backend.orchestration import audit
    from Backend.orchestration.contracts import AuditEventType

    digest = hashlib.sha256(f"{system_prompt}\x1f{user_prompt}".encode("utf-8")).hexdigest()
    written = audit.record(
        AuditEventType.EXTERNAL_LLM_TRANSFER, organization_id=tenant.organization_id, actor_id=tenant.user_id,
        resource_type="external_llm", resource_id=current.provider, job_id=job_id,
        metadata={"operation": operation, "provider": current.provider, "model": get_settings().llm_fallback_model,
                  "data_class": data_class, "redacted": current.redaction_required, "redactions": counts,
                  "characters": len(system_prompt) + len(user_prompt), "content_sha256": digest},
    )
    if written is None:
        # audit_required: no audit record, no transfer.
        raise PermissionError("External model transfer refused: the audit event could not be written.")
    return system_prompt, user_prompt
