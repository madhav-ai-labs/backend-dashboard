"""§24 / §25 — version snapshots and stale-job protection.

Every job records, when it is admitted, exactly which versions of its inputs it
was asked to work on:

    case       the judgment's source version (`case_source_versions`)
    artifact   the draft's text version (`drafting.content.content_version`)
    document   the uploaded file's storage hash, and whether it still exists
    model      the model the platform would route to
    pipeline   a hash of the operation's executor code

At START and again immediately BEFORE COMMIT, the inputs are resolved again and
compared. What happens when they differ is the operation's declared policy —
never an accident of timing:

    CANCEL    stop; commit nothing (a refine must not overwrite a newer edit)
    REQUEUE   run again against the new version (a refresh must not archive the
              analysis of text that has since changed)
    UPDATE    continue with refreshed inputs (at commit, run again instead)
    SNAPSHOT  finish against the admitted version and say so

Only `version_inputs` are compared; model and pipeline versions are recorded for
provenance, not treated as staleness — a code deploy does not invalidate a draft.

Two more things are recorded and never compared. `rule_versions` says which
version of the templates, the statutory tables, the drafting rules and the
citation verifier shaped and judged the result, so "why did this draft pass a
check that would fail today" has an answer. `policy` says what the work was for
and what may be done with what it handled.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

from Backend.db import fetch_one
from Backend.orchestration.contracts import StalePolicy, TenantContext


# ---------------------------------------------------------------------------
# Resolvers
# ---------------------------------------------------------------------------

def _case(payload: dict[str, Any], tenant: TenantContext) -> dict[str, Any] | None:
    case_uid = payload.get("case_uid") or tenant.case_uid
    if not case_uid:
        return None
    from Backend.research.source_version import current_source_version

    version = current_source_version(str(case_uid))
    if not version:
        return {"case_uid": case_uid, "exists": False}
    return {"case_uid": case_uid, "exists": True, "source_version_id": int(version["id"]),
            "version_no": int(version["version_no"])}


def _artifact(payload: dict[str, Any], tenant: TenantContext) -> dict[str, Any] | None:
    artifact_uid = payload.get("artifact_uid")
    if not artifact_uid:
        return None
    from Backend.drafting.content import content_version

    row = fetch_one(
        "SELECT content, updated_at FROM workspace_artifacts WHERE artifact_uid::text = %s AND organization_id = %s",
        [str(artifact_uid), tenant.organization_id],
    )
    if not row:
        return {"artifact_uid": artifact_uid, "exists": False}
    # The TEXT version: a bookkeeping write to content_json (a statutory decision,
    # a stored review) is not a change a refinement could overwrite.
    return {"artifact_uid": artifact_uid, "exists": True, "content_version": content_version(row["content"] or "")}


def _document(payload: dict[str, Any], tenant: TenantContext) -> dict[str, Any] | None:
    document_uid = payload.get("document_uid")
    if not document_uid:
        return None
    row = fetch_one(
        "SELECT storage_hash, COALESCE(is_deleted, FALSE) AS is_deleted FROM workspace_documents "
        "WHERE document_uid::text = %s AND organization_id = %s",
        [str(document_uid), tenant.organization_id],
    )
    if not row or row["is_deleted"]:
        return {"document_uid": document_uid, "exists": False}
    return {"document_uid": document_uid, "exists": True, "storage_hash": row["storage_hash"]}


def _authz(payload: dict[str, Any], tenant: TenantContext) -> dict[str, Any] | None:
    """The authorization version the job was admitted under.

    A job re-authorizes at start and again before it commits, so a revoked
    permission already stops it. Recording the version makes that visible
    afterwards: the audit trail and the job row say which state of the
    organization's permissions the work was authorized against, which is what
    "previously cached authorization decisions must not remain valid
    indefinitely" needs in order to be provable rather than asserted.
    """
    if tenant.organization_id is None:
        return None
    from Backend.authz.principal import read_versions

    org_version, user_version = read_versions(tenant.organization_id, tenant.user_id)
    return {"organization": int(org_version), "user": int(user_version)}


RESOLVERS: dict[str, Callable[[dict[str, Any], TenantContext], dict[str, Any] | None]] = {
    "case": _case,
    "artifact": _artifact,
    "document": _document,
    "authz": _authz,
}


def register_resolver(name: str, fn: Callable[[dict[str, Any], TenantContext], dict[str, Any] | None]) -> None:
    RESOLVERS[name] = fn


#: The files whose contents are rules: they decide what a result is built
#: from and whether it is called verified.
_RULE_FILES = {
    "templates": "drafting/templates_registry.py",
    "statutory": "drafting/statutory.py",
    # The statutory knowledge itself, moved out of `statutory.py` on 27 Dec 2026.
    # ⚠️ Without these three a draft would record which VALIDATOR checked it and
    # not which TABLES it was checked against -- and the tables are where a
    # section number, a forum mapping and a State's rent-control Act now live, so
    # they are the half that changes when the law is corrected.
    "provisions": "drafting/provisions.py",
    "notices": "drafting/notices.py",
    "tenancy": "drafting/tenancy.py",
    "analyzer": "drafting/analyzer.py",
    "citation_verifier": "rag/citation_verifier.py",
    "prompt_safety": "llm/prompt_safety.py",
}


@lru_cache(maxsize=1)
def rule_versions() -> dict[str, str]:
    """A short content hash of each rules file, as deployed in this process."""
    root = Path(__file__).resolve().parents[1]
    out: dict[str, str] = {}
    for name, rel in _RULE_FILES.items():
        try:
            # Line endings differ between checkouts; the rules do not.
            out[name] = hashlib.sha256((root / rel).read_bytes().replace(b"\r\n", b"\n")).hexdigest()[:12]
        except OSError:
            out[name] = "unknown"
    return out


def policy_for(op) -> dict[str, Any]:
    """What this job handles and what may be done with it.

    `training_allowed` is false for every operation and is not configurable:
    nothing in this codebase trains or fine-tunes a model, on anything. It is
    written down per job so the record can be shown rather than asserted.
    Sending a prompt to an external model is a separate, per-organization
    authorization (`llm/governance.py`), audited when it happens.
    """
    private = any(name in ("artifact", "document") for name in op.version_inputs)
    return {
        "purpose": op.name,
        "data_class": "workspace_private" if private else "corpus_and_query",
        "training_allowed": False,
        "external_model": "only_with_organization_authorization",
    }


def snapshot(op, payload: dict[str, Any], tenant: TenantContext) -> dict[str, Any]:
    from Backend.orchestration import control_plane

    inputs = {}
    for name in op.version_inputs:
        resolved = RESOLVERS[name](payload, tenant)
        if resolved is not None:
            inputs[name] = resolved
    models = control_plane.local_models()
    return {
        "inputs": inputs,
        # Always recorded, never compared: a permission change is handled by
        # re-authorizing (which refuses outright), not by staleness — cancelling
        # a job because an unrelated member's role changed would be noise.
        "authz_version": _authz(payload, tenant),
        "model_version": models[0] if models else None,
        "pipeline_version": op.pipeline_version,
        "rule_versions": rule_versions(),
        "policy": policy_for(op),
    }


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------

@dataclass
class StaleDecision:
    changed: bool
    action: str = "none"          # none | cancel | requeue | update | snapshot
    detail: str = ""
    policy: str = StalePolicy.NONE.value
    phase: str = "start"
    differences: dict[str, Any] = field(default_factory=dict)
    new_snapshot: dict[str, Any] | None = None
    new_payload: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"changed": self.changed, "action": self.action, "detail": self.detail, "policy": self.policy,
                "phase": self.phase, "differences": self.differences}


def _differences(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    out = {}
    for name in set(before) | set(after):
        if before.get(name) != after.get(name):
            out[name] = {"admitted": before.get(name), "now": after.get(name)}
    return out


_DETAIL = {
    "artifact": "The draft was edited while this was running, so the result was not applied over the newer text.",
    "case": "The judgment's text or metadata changed while this was running.",
    "document": "The document was replaced or deleted while this was running.",
}


def check(op, job: dict[str, Any], tenant: TenantContext, *, phase: str) -> StaleDecision:
    policy = op.stale_policy
    if policy is StalePolicy.NONE or not op.version_inputs:
        return StaleDecision(False, phase=phase)
    admitted = (job.get("version_snapshot") or {}).get("inputs") or {}
    payload = dict(job.get("payload") or {})
    current = snapshot(op, payload, tenant)
    diffs = _differences(admitted, current["inputs"])
    if not diffs:
        return StaleDecision(False, policy=policy.value, phase=phase)

    detail = " ".join(_DETAIL.get(name, f"{name} changed.") for name in sorted(diffs))
    decision = StaleDecision(True, policy=policy.value, phase=phase, detail=detail, differences=diffs,
                             new_snapshot=current)
    gone = any(isinstance(v.get("now"), dict) and v["now"].get("exists") is False for v in diffs.values())

    if policy is StalePolicy.CANCEL or gone:
        decision.action = "cancel"
        if gone and policy is not StalePolicy.CANCEL:
            decision.detail = "What this was working on no longer exists. " + detail
    elif policy is StalePolicy.SNAPSHOT:
        decision.action = "snapshot"
        decision.detail = detail + " The result reflects the version it was asked about."
    elif policy is StalePolicy.REQUEUE or (policy is StalePolicy.UPDATE and phase == "commit"):
        decision.action = "requeue"
        decision.new_payload = op.refresh_payload(payload, tenant) if op.refresh_payload else payload
    elif policy is StalePolicy.UPDATE:
        decision.action = "update"
        decision.new_payload = op.refresh_payload(payload, tenant) if op.refresh_payload else payload
    return decision
