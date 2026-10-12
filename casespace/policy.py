"""Where a matter's content may be processed, and who may say.

A matter carries one setting, `metadata.processing`:

    policy       the organisation's own rules decide (the default)
    local_only   nothing read from this matter leaves this deployment

Setting it is a classification decision — it changes where a client's
documents may go — so it needs `matter.classify`, not `matter.edit`, and the
change is recorded with the value before and after. The key is reserved: the
general metadata routes refuse to write it (`workspaces/router.py`), so an
editor cannot lift it by patching the matter.

`describe` answers the question a lawyer actually has: for me, on this matter,
today, could its content be sent to an external model — and if not, what
exactly stands in the way.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import audit as authz_audit, guard
from Backend.db import as_jsonb, db_cursor
from Backend.llm import governance

#: Keys of `workspace_matters.metadata` that only this module writes.
RESERVED_METADATA_KEYS: frozenset[str] = frozenset({"processing"})


def describe(matter_uid: str) -> dict[str, Any]:
    from Backend.orchestration import control_plane

    matter = guard.matter_or_404(matter_uid)
    marker = {"matter_id": matter.id, "task": "describe", "classification": matter.classification,
              "local_only": False}
    routing = governance.route(control_plane.tenant_from_request(), {"matter_uid": matter_uid}, marker=marker)
    return {
        "matter_uid": matter.uid,
        "mode": (matter.state or {}).get("processing") or governance.MATTER_BY_POLICY,
        "classification": matter.classification,
        "local_model": True,
        "external": {"permitted": not routing.local_only, "reasons": list(routing.reasons),
                     "data_classes": list(routing.data_classes)},
        "may_change": guard.check("matter.classify", matter).allowed,
        # Tasks that stay here whatever is decided above.
        "always_local": ["extract", "index"],
    }


def set_mode(matter_uid: str, mode: str) -> dict[str, Any]:
    if mode not in governance.PROCESSING_MODES:
        raise ValueError("Processing must be 'policy' or 'local_only'.")
    matter = guard.matter_or_404(matter_uid)
    guard.require("matter.classify", matter, not_found=False)
    p = guard.principal()
    previous = (matter.state or {}).get("processing") or governance.MATTER_BY_POLICY
    if previous != mode:
        with db_cursor(commit=True) as cur:
            cur.execute(
                "UPDATE workspace_matters SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb, "
                "updated_at = NOW() WHERE id = %s AND organization_id = %s",
                [as_jsonb({"processing": mode}), matter.id, matter.org_id])
            authz_audit.change(cur, p, "PERMISSION_CHANGED", organization_id=matter.org_id,
                               resource_type="matter", resource_id=matter.uid, action="matter.processing",
                               matter_id=matter.id, feature="matter",
                               previous={"processing": previous}, new={"processing": mode})
    return describe(matter_uid)


def reserved(keys) -> list[str]:
    """Which of these metadata keys the general routes may not write."""
    return sorted(set(keys) & RESERVED_METADATA_KEYS)
