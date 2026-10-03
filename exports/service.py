"""Durable exports: built once, downloaded a few times, then gone.

    create(p, scope=..., format=...)   -> a ready export (or a refusal)
    listing(p) / detail(p, uid)        -> what exists
    download(p, uid)                   -> (path, filename) and an audited count
    sweep()                            -> delete what has expired

Why the artifact expires and the downloads are counted: an export is a copy of
a customer's work. A link that works forever, or an unlimited number of times,
is a copy nobody is watching.

**Export stays available when a workspace is restricted.** `export` is a read
verb and `export.create` survives `read_only` and `frozen`, because the
standing policy is that a billing problem must never cost a customer the
ability to take their data out. A legal hold does not block an export either —
holds preserve, they do not hide.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import logging
import zipfile
from datetime import timedelta
from pathlib import Path
from typing import Any

from Backend.authz import (audit as authz_audit, clock, entitlements, guard,
                           settings as platform_settings)
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.exports import builder
from Backend.notifications.security import notify_security

log = logging.getLogger("madhav.exports")

#: How long a built export stays downloadable, and how many times.
DEFAULT_TTL_HOURS = 48
DEFAULT_MAX_DOWNLOADS = 5


class ExportError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _dir(org_id: int) -> Path:
    path = Path(get_settings().storage_path) / "exports" / str(org_id)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _ttl_hours(org_id: int) -> int:
    return platform_settings.get_int("exports.ttl_hours", DEFAULT_TTL_HOURS)


def _monthly_allowance(p: Principal) -> int | None:
    return entitlements.of(p.context).limit("exports_per_month")


def create(p: Principal, *, scope: str = "context", matter_uids: list[str] | None = None,
           format: str = "json", reason: str = "") -> dict[str, Any]:
    """Build an export now, and record what it contained.

    Synchronous: an export is a few queries and a file, and a customer asking
    for their data should not have to come back later for it. The counts go
    into the audit record; the content does not.
    """
    if p.context is None:
        raise ExportError("invalid", "Sign in to export.", status=403)
    org_id = int(p.context.id)
    # Two separate gates: the capability (who may export) and the plan's
    # allowance (whether this workspace includes export at all).
    require_capability("export.create", who=p)
    entitlements.require_allowance("data_export", who=p)
    if scope not in ("own", "context", "matters"):
        raise ExportError("invalid", "Unknown export scope.", status=422)
    if format not in ("json", "zip"):
        raise ExportError("invalid", "An export is JSON or a ZIP.", status=422)

    allowance = _monthly_allowance(p)
    if allowance is not None:
        used = fetch_one(
            "SELECT count(*) AS n FROM export_jobs WHERE organization_id = %s "
            "AND created_at > NOW() - INTERVAL '30 days' AND status <> 'failed'", [org_id])["n"]
        if int(used) >= int(allowance):
            raise ExportError("quota", f"This plan includes {allowance} exports a month.", status=429)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO export_jobs (organization_id, requested_by, scope, matter_uids, format, status,
                                     started_at)
            VALUES (%s, %s, %s, %s, %s, 'running', NOW())
            RETURNING id, export_uid::text AS uid
            """,
            [org_id, p.user_id, scope, list(matter_uids or []), format],
        )
        row = dict(cur.fetchone())

    try:
        document, counts = builder.build(p, scope=scope, matter_uids=matter_uids)
        document["exported_at"] = clock.now().isoformat()
        document["export_uid"] = row["uid"]
        payload, filename = _render(document, format, row["uid"])
        path = _dir(org_id) / filename
        path.write_bytes(payload)
        digest = hashlib.sha256(payload).hexdigest()
        expires = clock.now() + timedelta(hours=_ttl_hours(org_id))
        with db_cursor(commit=True) as cur:
            cur.execute(
                """
                UPDATE export_jobs SET status = 'ready', item_counts = %s, file_path = %s, sha256 = %s,
                       size_bytes = %s, expires_at = %s, max_downloads = %s, finished_at = NOW()
                 WHERE id = %s
                """,
                [as_jsonb(counts), str(path), digest, len(payload), expires,
                 platform_settings.get_int("exports.max_downloads", DEFAULT_MAX_DOWNLOADS), row["id"]],
            )
            # Counts only. An audit record that quoted the export would be a
            # second copy of the data it describes.
            notify_security(cur, "export_created", organization_id=org_id, roles=("owner",),
                            link="/settings/exports", entity_type="export", entity_uid=row["uid"],
                            email=False)
            authz_audit.change(cur, p, "EXPORT_CREATED", organization_id=org_id, resource_type="export",
                               resource_id=row["uid"], action="export.create", reason=reason or None,
                               new={"scope": scope, "format": format, "counts": counts,
                                    "size_bytes": len(payload), "sha256": digest})
    except Exception as exc:                                # noqa: BLE001 - recorded, then reported
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE export_jobs SET status = 'failed', error = %s, finished_at = NOW() "
                        "WHERE id = %s", [str(exc)[:1000], row["id"]])
        log.exception("export %s failed", row["uid"])
        raise ExportError("failed", "The export could not be built.", status=500) from None
    return detail(p, row["uid"])


def _render(document: dict, format: str, uid: str) -> tuple[bytes, str]:
    """The bytes to store, and what to call them."""
    pretty = json.dumps(document, indent=2, default=str).encode("utf-8")
    if format == "json":
        return pretty, f"madhav-export-{uid}.json"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("export.json", pretty)
        # A CSV per table as well, so the export is readable without a
        # programmer — the point of an export is that the customer can use it.
        for name in ("matters", "documents", "drafts", "events", "sessions", "practice_items"):
            rows = document.get(name) or []
            if not rows:
                continue
            text = io.StringIO()
            writer = csv.DictWriter(text, fieldnames=sorted({k for r in rows for k in r}),
                                    extrasaction="ignore")
            writer.writeheader()
            for item in rows:
                writer.writerow({k: _flat(v) for k, v in item.items()})
            archive.writestr(f"{name}.csv", text.getvalue())
        archive.writestr("README.txt",
                         "This is an export of your Madhav.ai workspace.\n\n"
                         "export.json  everything, as structured data\n"
                         "*.csv        the same records, one file per kind\n\n"
                         "Document files are not included; download them from the workspace.\n")
    return buffer.getvalue(), f"madhav-export-{uid}.zip"


def _flat(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, default=str)
    return value


# ---------------------------------------------------------------------------
# Reading and downloading
# ---------------------------------------------------------------------------

_COLS = ("id, export_uid::text AS uid, organization_id, requested_by, scope, matter_uids, format, status, "
         "item_counts, sha256, size_bytes, expires_at, max_downloads, downloads, last_download_at, error, "
         "created_at, finished_at, file_path")


def listing(p: Principal, *, limit: int = 25) -> list[dict[str, Any]]:
    """This caller's exports, and the organization's if they may export it.

    Someone without `export.create` sees only their own, so an export request
    is not a way to learn what an administrator took.
    """
    if p.context is None:
        raise ExportError("invalid", "Sign in to see exports.", status=403)
    mine_only = not (p.personal_owner or guard.allowed_capability("export.create", p))
    where = ["organization_id = %s"]
    params: list[Any] = [p.context.id]
    if mine_only:
        where.append("requested_by = %s")
        params.append(p.user_id)
    rows = fetch_all(f"SELECT {_COLS} FROM export_jobs WHERE {' AND '.join(where)} "
                     f"ORDER BY created_at DESC LIMIT %s", [*params, min(max(limit, 1), 100)])
    return [_public(dict(r)) for r in rows]


def detail(p: Principal, uid: str) -> dict[str, Any]:
    return _public(_own(p, uid))


def download(p: Principal, uid: str) -> tuple[Path, str, dict[str, Any]]:
    """The file, with the download counted and audited.

    Refuses once it has expired or been downloaded its allowed number of times:
    an export is a copy of the customer's work, and the count is the bound on
    how long that copy is reachable.
    """
    row = _own(p, uid)
    if row["status"] != "ready":
        raise ExportError("conflict", "That export is not ready.", status=409)
    if row["expires_at"] is not None and row["expires_at"] <= clock.now():
        raise ExportError("expired", "That export has expired. Create a new one.", status=410)
    if int(row["downloads"]) >= int(row["max_downloads"]):
        raise ExportError("exhausted", "That export has been downloaded the maximum number of times.",
                          status=410)
    path = Path(row["file_path"]) if row.get("file_path") else None
    if path is None or not path.exists():
        raise ExportError("missing", "That export's file is no longer available.", status=410)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE export_jobs SET downloads = downloads + 1, last_download_at = NOW() "
                    "WHERE id = %s RETURNING downloads", [row["id"]])
        downloads = int(cur.fetchone()["downloads"])
        authz_audit.change(cur, p, "EXPORT_DOWNLOADED", organization_id=int(row["organization_id"]),
                           resource_type="export", resource_id=uid, action="export.create",
                           new={"download": downloads, "of": int(row["max_downloads"])})
    return path, path.name, {"downloads": downloads, "max_downloads": int(row["max_downloads"])}


def sweep() -> dict[str, Any]:
    """Delete expired export files. The row stays, so the audit trail keeps it."""
    rows = fetch_all("SELECT id, file_path FROM export_jobs WHERE status = 'ready' "
                     "AND expires_at IS NOT NULL AND expires_at <= NOW() LIMIT 500")
    removed = 0
    for row in rows:
        path = Path(row["file_path"]) if row.get("file_path") else None
        if path is not None:
            try:
                path.unlink(missing_ok=True)
                removed += 1
            except OSError:
                pass
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE export_jobs SET status = 'expired', file_path = NULL WHERE id = %s",
                        [row["id"]])
    return {"expired": len(rows), "files_removed": removed}


def _own(p: Principal, uid: str) -> dict[str, Any]:
    """The export, if it is this caller's to see.

    Their own always; anyone else's in the same workspace only with
    `export.create`. Another organization's is simply not found.
    """
    if p.context is None:
        raise ExportError("not_found", "Not found.", status=404)
    try:
        row = fetch_one(f"SELECT {_COLS} FROM export_jobs WHERE export_uid::text = %s AND organization_id = %s",
                        [uid, p.context.id])
    except Exception:
        row = None
    if row is None:
        raise ExportError("not_found", "Not found.", status=404)
    row = dict(row)
    if int(row["requested_by"] or 0) != int(p.user_id or 0) and not (
            p.personal_owner or guard.allowed_capability("export.create", p)):
        raise ExportError("not_found", "Not found.", status=404)
    return row


def _public(row: dict[str, Any]) -> dict[str, Any]:
    """What the API returns: never the path on disk."""
    row.pop("id", None)
    row.pop("file_path", None)
    row.pop("organization_id", None)
    row.pop("requested_by", None)
    return to_jsonable(row)
