"""Files follow the same model: view ≠ download, no paths, no shared export folder.

    python Backend/scratchpad/authz_storage_check.py

Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import tempfile
from pathlib import Path

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.config import get_settings
from Backend.db import db_cursor, fetch_one

s = Suite("authorization and storage")
fx = Fixture()
api = Api()

try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    erin = fx.user("Erin")
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    m1 = fx.matter(firm_a, alice, "Files")
    fx.assign(firm_a, m1, bob, "drafter")
    fx.assign(firm_a, m1, carol, "drafter")
    PDF = b"%PDF-1.4 storage check " + fx.run.encode()
    doc = fx.document(firm_a, alice, matter=m1, file_bytes=PDF)
    doc_b = fx.document(firm_b, erin, file_bytes=b"%PDF-1.4 other firm")
    A, B, C, E = (api.as_user(alice, firm_a), api.as_user(bob, firm_a), api.as_user(carol, firm_a),
                  api.as_user(erin, firm_b))

    s.section("view and download are different permissions")
    fx.grant(firm_a, carol, verbs=["view"], resource=doc)
    r = C.get(f"/documents/{doc.uid}/file")
    s.check("a view grant opens the file inline", r.status_code == 200 and r.content == PDF
            and r.headers["content-disposition"].startswith("inline"))
    s.check("…but not as a download", C.get(f"/documents/{doc.uid}/file?download=true").status_code == 403)
    r = B.get(f"/documents/{doc.uid}/file?download=true")
    s.check("the junior (download in profile) downloads it as an attachment",
            r.status_code == 200 and r.headers["content-disposition"].startswith("attachment")
            and r.headers.get("cache-control") == "private, no-store")
    s.check("…and every download is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND action = 'document.download' "
        "AND decision = 'ALLOW'", [bob.id])["n"] >= 1)
    s.check("a denied download is audited too", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND action = 'document.download' "
        "AND decision = 'DENY'", [carol.id])["n"] >= 1)
    s.check("another firm's file is 404 either way",
            E.get(f"/documents/{doc.uid}/file").status_code == 404 and
            B.get(f"/documents/{doc_b.uid}/file?download=true").status_code == 404)

    s.section("no storage paths, and nothing outside storage is ever served")
    responses = [B.get(f"/documents/{doc.uid}"), B.get("/documents"), B.get(f"/documents/{doc.uid}?include_text=true")]
    up = B.post(f"/documents/upload?matter_uid={m1.uid}", files={"file": ("brief.txt", b"brief text", "text/plain")})
    responses.append(up)
    s.check("an upload is stored", up.status_code == 200, up.text[:200])
    root = str(get_settings().storage_path)
    s.check("no response carries a storage path or hash",
            not any("storage_path" in r.text or "storage_hash" in r.text or root.replace("\\", "\\\\") in r.text
                    for r in responses))
    uploaded = up.json()
    stored = fetch_one("SELECT storage_path, organization_id FROM workspace_documents WHERE document_uid::text = %s",
                       [uploaded["document_uid"]])
    s.check("uploads land in the context's own folder",
            Path(stored["storage_path"]).parent.name == str(firm_a.id))
    outside = Path(tempfile.gettempdir()) / f"authz-outside-{fx.run}.txt"
    outside.write_text("must never be served", encoding="utf-8")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE workspace_documents SET storage_path = %s WHERE id = %s", [str(outside), doc.id])
    r = A.get(f"/documents/{doc.uid}/file")
    s.check("a row pointing outside storage/uploads is never served", r.status_code == 404
            and b"must never be served" not in r.content)
    env_path = Path(__file__).resolve().parents[1] / ".env"
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE workspace_documents SET storage_path = %s WHERE id = %s",
                    [str(get_settings().storage_path / "uploads" / ".." / ".." / ".env"), doc.id])
    r = A.get(f"/documents/{doc.uid}/file")
    s.check("…nor a traversal back out of it", r.status_code == 404 and b"DB_" not in r.content)
    outside.unlink(missing_ok=True)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE workspace_documents SET is_deleted = TRUE WHERE id = %s", [doc.id])
    s.check("a deleted document's file is gone", A.get(f"/documents/{doc.uid}/file").status_code == 404)

    s.section("exports are private and temporary")
    art = fx.artifact(firm_a, alice, matter=m1, content="<h2>Grounds</h2><p>One.</p>")
    shared = get_settings().storage_path / "exports"
    before = set(shared.glob("*")) if shared.exists() else set()
    temp_root = Path(tempfile.gettempdir())
    temp_before = set(temp_root.glob("madhav-export-*"))
    r = A.get(f"/artifacts/{art.uid}/export/md")
    s.check("the owner exports", r.status_code == 200 and b"Grounds" in r.content)
    after = set(shared.glob("*")) if shared.exists() else set()
    s.check("nothing is written to the shared storage/exports folder", after == before)
    s.check("the private temporary folder is removed once sent",
            set(temp_root.glob("madhav-export-*")) == temp_before)
    r = A.get(f"/artifacts/{art.uid}/export/docx")
    s.check("a docx export works the same way", r.status_code == 200
            and set(temp_root.glob("madhav-export-*")) == temp_before)
    from Backend.artifacts.exporters import export_markdown

    one, two = export_markdown("Same title", "<p>A</p>"), export_markdown("Same title", "<p>B</p>")
    s.check("two exports with the same title never share a file",
            one != two and one.read_text(encoding="utf-8") != two.read_text(encoding="utf-8"))
    from Backend.artifacts.exporters import remove_export

    remove_export(one)
    remove_export(two)
    s.check("…and are removable", not one.exists() and not two.exists())
    s.check("an intern cannot export at all", C.get(f"/artifacts/{art.uid}/export/md").status_code == 403)

    s.section("avatars")
    s.check("another firm's member's avatar is not served", E.get(f"/account/avatar/{alice.uid}").status_code == 404)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
