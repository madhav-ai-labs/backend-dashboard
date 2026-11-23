"""A bundle somebody outside can check, and nothing they should not see.

    evidence.bundle()     the compliance evidence, assembled now

## What this is for

An auditor, a customer's security team or counsel asks: what does this system
do about X, and how do you know. The answer in this repository is already
written down in several places — the control register, the data map, the
processor list, the claims register, the audit chain's own verification — and
until now it could only be read by somebody with the repository in front of
them.

This assembles those into one document, and it is **evidence of the system**,
never evidence from a workspace. There is not a matter, a document, a draft or
a person's name in it.

## It reports its own weaknesses

The control register is currently built from a cached extraction, because the
risk register it reads is not on disk — so the register says in its own header
that it is "not a verified build". The bundle carries that through rather than
quietly presenting 727 controls as checked. Anything a bundle will not admit
about itself is the first thing an auditor finds.

## Exporting it is a step-up action

`platform.audit.export` is in the step-up set: taking evidence out is itself
something that should be recorded, and the person doing it should have just
proved they are themselves. The bundle is audited as it is produced.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.trust import audit as trust_audit

log = logging.getLogger(__name__)

BACKEND = Path(__file__).resolve().parents[1]
COMPLIANCE = BACKEND / "compliance"


def _register_summary() -> dict[str, Any]:
    """The control register's own numbers, read from the file it generates.

    Parsed rather than recounted: the register is built by
    `compliance/tools/build_register.py` from the risk register, and a second
    count here would be a second answer.
    """
    path = COMPLIANCE / "CONTROL_REGISTER.md"
    if not path.exists():
        return {"present": False,
                "note": "compliance/CONTROL_REGISTER.md is not present on this deployment."}
    text = path.read_text(encoding="utf-8", errors="replace")
    import re

    states = {name: int(count) for name, count in re.findall(
        r"^\| (Implemented|Partial|Gap|Not in these repos|Not applicable) \| (\d+) \|",
        text, re.MULTILINE)}
    gaps = re.findall(r"^\| ([A-Z]+-\d+) \| ([^|]+)\|", text, re.MULTILINE)
    verified = "not a verified build" not in text
    return {
        "present": True,
        "states": states,
        "gap_ids": [gap_id for gap_id, _ in gaps][:40],
        # The register says this about itself when the risk register it reads
        # is missing. Carried through rather than smoothed over: a bundle that
        # will not admit its own weakness is the first thing an auditor finds.
        "verified_build": verified,
        "note": ("Built from the risk register." if verified else
                 "NOT a verified build: the risk register was not on disk when this was "
                 "generated, so the rows came from a cached extraction and a change to the "
                 "register since then cannot have been noticed."),
    }


def _json_file(name: str, key: str) -> dict[str, Any]:
    path = COMPLIANCE / name
    if not path.exists():
        return {"present": False, "count": 0}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {"present": True, "count": 0, "note": "The file could not be read as JSON."}
    rows = data.get(key) or []
    return {"present": True, "count": len(rows)}


def _retention() -> dict[str, Any]:
    """The retention windows actually in force, from the settings that hold them."""
    from Backend.authz import settings as platform_settings

    known = ("retention.job_records_days", "retention.search_events_days",
             "retention.outbound_messages_days", "privacy.response_days",
             "stepup.ttl_seconds", "external_share.max_days")
    return {key: platform_settings.get(key, None) for key in known}


def bundle(actor: Principal, *, reason: str, password: str | None = None,
           totp: str | None = None) -> dict[str, Any]:
    """Assemble the evidence. Audited as it is produced.

    Everything in it is about the system: which controls are implemented, where
    every store of data is and how long it is kept, which outside services can
    be configured, and whether every audit chain verifies. Nothing in it comes
    from a workspace.
    """
    with sensitive.perform(actor, "platform.audit.export", action="trust.evidence_bundle",
                           payload={"bundle": "compliance"}, reason=reason,
                           impact="Produces a record of what this system does and how it is "
                                  "known. Contains no customer data.",
                           target_type="evidence", target_id="compliance",
                           password=password, totp=totp) as cur:
        assembled = _assemble()
        authz_audit.change(cur, actor, "PLATFORM_EVIDENCE_EXPORTED",
                           organization_id=trust_audit._platform_org(),
                           resource_type="evidence", resource_id="compliance",
                           action="platform.audit.export", reason=reason,
                           new={"chains_checked": assembled["audit"]["chains"],
                                "chains_broken": assembled["audit"]["broken"],
                                "chains_orphaned": assembled["audit"]["broken_orphaned"],
                                "register_verified": assembled["control_register"]
                                .get("verified_build")})
    return assembled


def _assemble() -> dict[str, Any]:
    from datetime import datetime, timezone

    integrity = trust_audit.integrity()
    counts = {}
    for table, label in (("audit_events", "audit_events"), ("support_grants", "support_grants"),
                         ("deletion_requests", "deletion_requests"),
                         ("privacy_requests", "privacy_requests"),
                         ("export_jobs", "export_jobs")):
        counts[label] = (int(fetch_one(f"SELECT count(*) AS n FROM {table}")["n"])
                         if table_exists(table) else None)
    return {
        "generated_at": datetime.now(timezone.utc),
        "contains_customer_data": False,
        "control_register": _register_summary(),
        "data_map": _json_file("data_map.json", "stores"),
        "processors": _json_file("processors.json", "processors"),
        "audit": {
            "chains": integrity.get("chains", 0),
            "checked": integrity.get("checked", 0),
            "broken": integrity.get("broken", 0),
            # Carried through rather than folded into the number above: a chain
            # left behind by a removed organization cannot verify because its
            # rows went with it, and an auditor should be told that rather than
            # shown a clean total that hides it.
            "broken_orphaned": integrity.get("broken_orphaned", 0),
            # Only a pass that verified **every** chain may say every chain is
            # intact. `integrity()` orders by event count and caps, so on a
            # deployment with more tenants than the cap the smallest chains go
            # unchecked — and this line used to turn that sample into a claim
            # about all of them, in the one document that exists to admit what
            # it has not established.
            "chains_checked": integrity.get("chains", 0),
            "chains_total": integrity.get("total_chains", 0),
            "all_live_chains_intact": (integrity.get("broken", 0) == 0
                                       and integrity.get("configured", False)
                                       and not integrity.get("truncated", False)),
            "truncated": integrity.get("truncated", False),
            "truncation_note": (
                "Chain verification is capped, and more chains exist than were checked, so "
                "nothing here says every chain is intact — only that none of the "
                f"{integrity.get('chains', 0)} largest of {integrity.get('total_chains', 0)} "
                "failed."
                if integrity.get("truncated", False) else None),
            "note": integrity.get("note"),
        },
        "retention_settings": _retention(),
        "record_counts": counts,
        "privacy": _privacy_counts(),
        "known_gaps_note":
            "The register's own gap list is the authoritative one. Three monitoring controls "
            "(MON-001, MON-002, MON-010) are detected and surfaced by trust/security.py and "
            "still have no alerting channel, so they remain partly open.",
    }


def _privacy_counts() -> dict[str, Any]:
    if not table_exists("privacy_requests"):
        return {"configured": False}
    row = fetch_one(
        """
        SELECT count(*) AS total,
               count(*) FILTER (WHERE status NOT IN ('fulfilled', 'refused', 'withdrawn')) AS open,
               count(*) FILTER (WHERE closed_at IS NULL AND due_at < NOW()) AS overdue,
               count(*) FILTER (WHERE status = 'fulfilled') AS fulfilled,
               count(*) FILTER (WHERE status = 'refused') AS refused
          FROM privacy_requests
        """) or {}
    return {"configured": True, **{k: int(v or 0) for k, v in row.items()}}


def processors() -> list[dict[str, Any]]:
    """Every outside service this deployment can be configured to use.

    Read from `compliance/processors.json`, which `compliance_check` already
    holds to naming every service a setting can point at — so this cannot list
    fewer than the code can reach.
    """
    path = COMPLIANCE / "processors.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("processors", [])
    except ValueError:
        return []


def stores() -> list[dict[str, Any]]:
    """Every place this product keeps data, what it is for, and how it is removed.

    `compliance/data_map.json`, which `compliance_check` fails the build over
    if a table in `schema/` is missing from it.
    """
    path = COMPLIANCE / "data_map.json"
    if not path.exists():
        return []
    try:
        return json.loads(path.read_text(encoding="utf-8")).get("stores", [])
    except ValueError:
        return []
