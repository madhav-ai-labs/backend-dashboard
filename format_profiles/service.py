"""Firm format profiles, and the Word files drafts came from.

Both live in `schema/document_format.sql`, which is applied by hand like every
other schema file here. Until it is, `available()` is false and every route
answers that the feature is not set up on this deployment — the same bargain
CaseSpace makes, so a deployment without the tables keeps working rather than
failing halfway through a request.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from Backend.auth.context import get_current_context
from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, to_jsonable

_installed: bool | None = None


def available() -> bool:
    """Whether this deployment has the document-format tables.

    Both are checked, not one: a deployment that applied an earlier version of
    the file should be told the feature is absent rather than discover the
    second table missing halfway through an import.

    `document_sources.preserved` is checked for the same reason, one level
    down. It was added to `document_format.sql` after the tables themselves, so
    a deployment that applied the file in between has both tables and no
    column — which `table_exists` alone calls "installed" and the first import
    then fails on.
    """
    global _installed
    if _installed is None:
        from Backend.db import column_exists, table_exists

        _installed = (
            table_exists("format_profiles")
            and table_exists("document_sources")
            and column_exists("document_sources", "preserved")
        )
    return _installed


class NotSetUp(RuntimeError):
    """The schema file has not been applied on this deployment."""


def _require() -> None:
    if not available():
        raise NotSetUp(
            "Firm formatting templates are not set up on this deployment. "
            "Apply Backend/schema/document_format.sql to enable them."
        )


def _storage() -> Path:
    """Where original `.docx` packages are kept.

    On disk rather than in a column: a Word file with images is megabytes, and
    `workspace_artifacts.metadata` is snapshotted into `metadata.versions` on
    every autosave — a package stored there would be copied every 1.5 seconds.
    """
    root = Path(get_settings().storage_dir) / "document_sources"
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# Firm format profiles
# ---------------------------------------------------------------------------

def list_profiles() -> list[dict[str, Any]]:
    if not available():
        return []
    ctx = get_current_context()
    return rows(
        """
        SELECT format_profile_uid::text, name, kind, document_family, spec, source,
               unsupported, schema_version, is_default, created_at, updated_at
        FROM format_profiles
        WHERE organization_id = %s
        ORDER BY is_default DESC, updated_at DESC
        """,
        [ctx.organization_id],
    )


def rows(sql: str, params: list[Any]) -> list[dict[str, Any]]:
    return [to_jsonable(row) for row in fetch_all(sql, params)]


def get_profile(profile_uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT format_profile_uid::text, name, kind, document_family, spec, source,
               unsupported, schema_version, is_default
        FROM format_profiles
        WHERE format_profile_uid::text = %s AND organization_id = %s
        """,
        [profile_uid, ctx.organization_id],
    )
    return to_jsonable(row) if row else None


def type_profile(document_family: str, document_type: str) -> dict[str, Any] | None:
    """Rung 3: a profile for one kind of pleading.

    More specific wins — a profile for `bail_regular` beats one for the whole
    criminal family, which beats one for `*`. That ordering is the whole point
    of a ladder: a firm can say "our bail applications are laid out like this"
    without restating everything else about every other document.
    """
    if not available():
        return None
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT format_profile_uid::text, name, spec, document_family
        FROM format_profiles
        WHERE organization_id = %s AND kind = 'document_type'
          AND document_family IN (%s, %s, '*')
        ORDER BY CASE document_family WHEN %s THEN 0 WHEN %s THEN 1 ELSE 2 END
        LIMIT 1
        """,
        [ctx.organization_id, document_type, document_family, document_type, document_family],
    )
    return to_jsonable(row) if row else None


def default_profile() -> dict[str, Any] | None:
    """The firm's default, if it has set one. Rung 4 of the ladder."""
    if not available():
        return None
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT format_profile_uid::text, name, spec
        FROM format_profiles
        WHERE organization_id = %s AND is_default
        """,
        [ctx.organization_id],
    )
    return to_jsonable(row) if row else None


def create_profile(
    *,
    name: str,
    spec: dict[str, Any],
    source: dict[str, Any],
    unsupported: list[dict[str, Any]] | None = None,
    kind: str = "firm_template",
    document_family: str = "*",
    make_default: bool = False,
) -> dict[str, Any]:
    _require()
    ctx = get_current_context()
    if make_default:
        # One default per organization, enforced by a partial unique index too.
        # Cleared first so the index never sees two.
        execute(
            "UPDATE format_profiles SET is_default = FALSE WHERE organization_id = %s AND is_default",
            [ctx.organization_id],
        )
    created = execute(
        """
        INSERT INTO format_profiles
            (organization_id, created_by, name, kind, document_family, spec, source,
             unsupported, is_default)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING format_profile_uid::text, name, kind, document_family, spec, source,
                  unsupported, schema_version, is_default
        """,
        [ctx.organization_id, ctx.user_id, name, kind, document_family,
         as_jsonb(spec), as_jsonb(source), as_jsonb(unsupported or []), make_default],
        returning=True,
    )
    return to_jsonable(created[0])


def set_default(profile_uid: str) -> dict[str, Any] | None:
    _require()
    ctx = get_current_context()
    execute(
        "UPDATE format_profiles SET is_default = FALSE WHERE organization_id = %s AND is_default",
        [ctx.organization_id],
    )
    rows_ = execute(
        """
        UPDATE format_profiles SET is_default = TRUE, updated_at = NOW()
        WHERE format_profile_uid::text = %s AND organization_id = %s
        RETURNING format_profile_uid::text, name, kind, spec, is_default
        """,
        [profile_uid, ctx.organization_id],
        returning=True,
    )
    return to_jsonable(rows_[0]) if rows_ else None


def delete_profile(profile_uid: str) -> bool:
    _require()
    ctx = get_current_context()
    rows_ = execute(
        "DELETE FROM format_profiles WHERE format_profile_uid::text = %s AND organization_id = %s "
        "RETURNING id",
        [profile_uid, ctx.organization_id],
        returning=True,
    )
    return bool(rows_)


# ---------------------------------------------------------------------------
# Original Word packages
# ---------------------------------------------------------------------------

def store_source(
    *,
    data: bytes,
    filename: str,
    census: dict[str, Any],
    artifact_id: int | None = None,
    preserved: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Keep an imported `.docx` so an export can patch it rather than rebuild it.

    Returns `None` when the tables are absent: importing must still work on a
    deployment without them, it simply cannot offer the original-fidelity
    export afterwards.
    """
    if not available():
        return None
    ctx = get_current_context()
    digest = hashlib.sha256(data).hexdigest()
    path = _storage() / f"{ctx.organization_id}-{digest[:32]}.docx"
    if not path.exists():
        path.write_bytes(data)

    created = execute(
        """
        INSERT INTO document_sources
            (organization_id, artifact_id, filename, byte_size, sha256, storage_path,
             census, preserved)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING document_source_uid::text, filename, byte_size, sha256, census, preserved
        """,
        [ctx.organization_id, artifact_id, filename, len(data), digest, str(path),
         as_jsonb(census), as_jsonb(preserved or [])],
        returning=True,
    )
    return to_jsonable(created[0])


def source_for_artifact(artifact_id: int) -> dict[str, Any] | None:
    """The Word file a draft came from, if it came from one."""
    if not available():
        return None
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT document_source_uid::text, filename, storage_path, census, preserved
        FROM document_sources
        WHERE artifact_id = %s AND organization_id = %s
        ORDER BY created_at DESC LIMIT 1
        """,
        [artifact_id, ctx.organization_id],
    )
    return to_jsonable(row) if row else None


def source_bytes(source: dict[str, Any]) -> bytes | None:
    """The stored package, or None if the file is gone from disk."""
    path = Path(str(source.get("storage_path") or ""))
    try:
        return path.read_bytes()
    except OSError:
        # Reported as absent rather than raised: an export falls back to
        # regenerating from the house profile, which is a worse answer than the
        # original but a much better one than a failure.
        return None


def purge_sources(*, artifact_id: int | None = None,
                  organization_id: int | None = None) -> dict[str, Any]:
    """Remove stored original packages — the row and the file on disk.

    Called by `retention/deletion.py`'s derived step when a draft is purged.
    The cascade alone is not enough: a purged artifact's row is kept as a
    tombstone, so nothing cascades from it, and the `.docx` would have outlived
    the draft it belonged to. A client's Word file surviving a matter's deletion
    is the plainest kind of retention failure there is.

    **Reference counted.** Stored packages are content-addressed per
    organization, so two drafts imported from the same file share one path on
    disk. The file is unlinked only once no row still points at it; otherwise
    purging one draft would empty another's original.
    """
    if not available() or (artifact_id is None and organization_id is None):
        return {"originals_removed": 0}
    # `execute(..., returning=True)`, not `fetch_all`: the read helpers do not
    # commit, so a delete through one of them would roll back and the purge
    # would record a removal that never happened.
    if artifact_id is not None:
        rows_found = execute(
            "DELETE FROM document_sources WHERE artifact_id = %s RETURNING storage_path",
            [artifact_id], returning=True) or []
    else:
        rows_found = execute(
            "DELETE FROM document_sources WHERE organization_id = %s RETURNING storage_path",
            [organization_id], returning=True) or []
    removed = files = 0
    for row in rows_found:
        removed += 1
        path = str(row.get("storage_path") or "")
        if not path:
            continue
        still = fetch_one("SELECT 1 AS held FROM document_sources WHERE storage_path = %s LIMIT 1",
                          [path])
        if still:
            continue
        try:
            Path(path).unlink(missing_ok=True)
            files += 1
        except OSError:
            # The row is gone either way, which is what the record of the purge
            # must not overstate: the file is reported as not removed.
            pass
    return {"originals_removed": removed, "original_files_removed": files}
