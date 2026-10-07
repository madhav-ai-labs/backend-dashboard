"""An uploaded file is judged by its bytes, stored under our name, served
without running, and read under limits.

    python Backend/scratchpad/upload_safety_check.py

Risk register: EX-009, FE-003, DOC-001, DOC-002, DOC-003, DOC-011, DOC-012, DOC-013, DOC-019, FILE-002,
FILE-003, FILE-004, FILE-005, FILE-006, EVID-005. Self-cleaning.
"""
from __future__ import annotations

import os

# Small limits, so the hostile files this suite builds are small too.
os.environ["MAX_UPLOAD_PAGES"] = "5"
os.environ["MAX_ARCHIVE_UNCOMPRESSED_MB"] = "20"

import authz_http  # noqa: E402,F401  (authentication on)

import io  # noqa: E402
import tempfile  # noqa: E402
import zipfile  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from authz_fixture import Fixture, Suite  # noqa: E402
from authz_http import Api  # noqa: E402

from Backend.auth.context import reset_context, set_context  # noqa: E402
from Backend.config import get_settings  # noqa: E402
from Backend.db import fetch_one  # noqa: E402
from Backend.documents import sandbox  # noqa: E402
from Backend.security import filetype  # noqa: E402

s = Suite("upload safety")
fx = Fixture()
api = Api()
work = Path(tempfile.mkdtemp(prefix="madhav-upload-check-"))

HTML = b"<!doctype html><html><body><script>fetch('/account/export')</script>" + fx.run.encode() + b"</body></html>"
SVG = b"<?xml version='1.0'?><svg xmlns='http://www.w3.org/2000/svg' onload='alert(1)'></svg>"
PDF = b"%PDF-1.4\n" + fx.run.encode() + b"\n%%EOF"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def docx_with(member_bytes: int) -> bytes:
    """A zip that is a DOCX by its member list, with one highly compressible part."""
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "<Types/>")
        archive.writestr("word/document.xml", b"\x00" * member_bytes)
    return out.getvalue()


def pdf_with(pages: int) -> bytes:
    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def stored(uid: str) -> dict:
    return fetch_one("SELECT storage_path, mime_type, file_name, metadata FROM workspace_documents "
                     "WHERE document_uid::text = %s", [uid])


try:
    alice = fx.user("Alice")
    carol = fx.user("Carol")
    firm = fx.firm("Firm", owner=alice)
    fx.member(firm, carol, "intern")
    matter = fx.matter(firm, alice, "Uploads")
    fx.assign(firm, matter, carol, "drafter")
    A, C = api.as_user(alice, firm), api.as_user(carol, firm)
    folder = get_settings().storage_path / "uploads" / str(firm.id)

    s.section("the type is read from the bytes")
    s.check("a PDF is a PDF", filetype.sniff(PDF, "a.pdf").mime == "application/pdf")
    s.check("a PNG is a PNG whatever it is called", filetype.sniff(PNG, "a.pdf").mime == "image/png")
    s.check("HTML called .pdf is HTML", filetype.sniff(HTML, "order.pdf").mime == "text/html")
    s.check("HTML called .txt is HTML", filetype.sniff(HTML, "notes.txt").mime == "text/html")
    s.check("HTML behind a byte-order mark is HTML", filetype.sniff(b"\xef\xbb\xbf" + HTML, "x.txt").mime == "text/html")
    s.check("an SVG is not an image to show", filetype.sniff(SVG, "logo.png").mime == "image/svg+xml"
            and not filetype.sniff(SVG, "logo.png").inline)
    s.check("a DOCX is recognised by its contents", filetype.sniff(docx_with(10), "x.bin").mime == filetype.DOCX)
    s.check("a bare zip is not a document", filetype.sniff(
        (lambda b: (zipfile.ZipFile(b, "w").writestr("a.txt", "x"), b.getvalue())[1])(io.BytesIO()),
        "x.docx").mime == "application/zip")
    s.check("unknown binary is only ever a download", filetype.sniff(b"\x00\x01\x02\xff" * 40, "x.pdf").mime
            == filetype.OCTET)
    s.check("plain text is plain text", filetype.sniff(b"Order dated 1 March.", "order.txt").mime == "text/plain")
    s.check("a Windows executable is refused by its header",
            isinstance(s.raises(filetype.sniff, b"MZ\x90\x00" + b"\x00" * 60, "order.pdf"), filetype.BlockedFile))
    s.check("…and a script by its extension",
            isinstance(s.raises(filetype.sniff, b"echo hi", "run.bat"), filetype.BlockedFile))
    s.check("only four types are ever shown in place", filetype.INLINE_TYPES == frozenset(
        {"application/pdf", "image/png", "image/jpeg", "text/plain"}))

    s.section("an HTML upload is stored as what it is and never rendered")
    up = A.post(f"/documents/upload?matter_uid={matter.uid}",
                files={"file": ("order.pdf", HTML, "application/pdf")})
    s.check("the upload is accepted", up.status_code == 200, up.text[:200])
    html_uid = up.json()["document_uid"]
    row = stored(html_uid)
    s.check("the stored type is the detected one, not the declared one", row["mime_type"] == "text/html",
            row["mime_type"])
    s.check("…and the claim is kept for the record", row["metadata"].get("declared_mime") == "application/pdf"
            and row["metadata"].get("detected_kind") == "html", row["metadata"])
    r = A.get(f"/documents/{html_uid}/file")
    s.check("opening it downloads it", r.status_code == 200
            and r.headers["content-disposition"].startswith("attachment"), r.headers.get("content-disposition"))
    s.check("…as bytes, not as a page", r.headers["content-type"].startswith("application/octet-stream"),
            r.headers.get("content-type"))
    s.check("…sandboxed, and not to be sniffed", "sandbox" in r.headers.get("content-security-policy", "")
            and r.headers.get("x-content-type-options") == "nosniff")
    fx.grant(firm, carol, verbs=["view"], resource=__import__("Backend.authz.resources", fromlist=["x"]).document(html_uid))
    s.check("a reader without download cannot have it at all",
            C.get(f"/documents/{html_uid}/file").status_code == 403)

    s.section("a PDF is still shown in place")
    up = A.post(f"/documents/upload?matter_uid={matter.uid}", files={"file": ("order.pdf", PDF, "text/html")})
    pdf_uid = up.json()["document_uid"]
    r = A.get(f"/documents/{pdf_uid}/file")
    s.check("inline, as a PDF", r.status_code == 200 and r.headers["content-disposition"].startswith("inline")
            and r.headers["content-type"].startswith("application/pdf") and r.content == PDF)
    s.check("…not framable, not cached", "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
            and r.headers.get("cache-control") == "private, no-store")

    s.section("executables are refused before anything is written")
    before = set(folder.glob("*"))
    rows_before = fetch_one("SELECT count(*) AS n FROM workspace_documents WHERE organization_id = %s", [firm.id])["n"]
    r1 = A.post("/documents/upload", files={"file": ("order.pdf", b"MZ\x90\x00" + b"\x00" * 200, "application/pdf")})
    r2 = A.post("/documents/upload", files={"file": ("setup.exe", b"plain text really", "text/plain")})
    s.check("by header and by extension", r1.status_code == 422 and r2.status_code == 422,
            (r1.status_code, r2.status_code))
    s.check("no file and no row is left behind", set(folder.glob("*")) == before and fetch_one(
        "SELECT count(*) AS n FROM workspace_documents WHERE organization_id = %s", [firm.id])["n"] == rows_before)

    s.section("the file is stored under our name, not the sender's")
    name = "..\\..\\Sharma-v-State-confidential.txt"
    up = A.post("/documents/upload", files={"file": (name, b"Bail note " + fx.run.encode(), "text/plain")})
    s.check("a traversal filename is accepted as a plain name", up.status_code == 200, up.text[:200])
    row = stored(up.json()["document_uid"])
    path = Path(row["storage_path"])
    s.check("the file is inside the organization's folder", path.parent == folder and path.is_file(), str(path.parent))
    s.check("the party's name is not in the path", "sharma" not in path.name.lower() and ".." not in path.name)
    s.check("the display name is kept, without the directories", ".." not in row["file_name"]
            and row["file_name"].endswith("Sharma-v-State-confidential.txt"), row["file_name"])
    again = A.post("/documents/upload", files={"file": (name, b"Bail note " + fx.run.encode(), "text/plain")})
    other = Path(stored(again.json()["document_uid"])["storage_path"])
    s.check("the same bytes twice are two files (deleting one keeps the other)", other != path and other.is_file())

    s.section("reading is done by a child process, under limits")
    env = sandbox._child_environment()
    s.check("the child is given no credentials", not any(
        k.upper().startswith(("DB_", "PG", "RAZORPAY", "DATABASE", "LLM_", "SESSION", "APP_SECRET"))
        or "PASSWORD" in k.upper() or "KEY" in k.upper() or "TOKEN" in k.upper() for k in env), sorted(env))
    note = work / "note.txt"
    note.write_text("First hearing on 3 March 2024. " * 40, encoding="utf-8")
    got = sandbox.extract(note, "text/plain")
    s.check("a text file is read", "First hearing" in got.text and not got.truncated)
    small = work / "small.pdf"
    small.write_bytes(pdf_with(3))
    s.check("a PDF inside the page limit is read", isinstance(sandbox.extract(small, "application/pdf"),
                                                              sandbox.Extracted))
    flood = work / "flood.pdf"
    flood.write_bytes(pdf_with(9))
    refused = s.raises(sandbox.extract, flood, "application/pdf")
    s.check("a PDF past the page limit is refused unread", isinstance(refused, sandbox.ExtractionRefused)
            and refused.code == "too_many_pages", repr(refused))
    bomb = work / "bomb.docx"
    bomb.write_bytes(docx_with(30 * 1024 * 1024))
    refused = s.raises(sandbox.extract, bomb, filetype.DOCX)
    s.check("a DOCX that expands past the ceiling is refused before parsing",
            isinstance(refused, sandbox.ExtractionRefused) and refused.code == "too_large"
            and bomb.stat().st_size < 200_000, (repr(refused), bomb.stat().st_size))
    dense = work / "dense.docx"
    dense.write_bytes(docx_with(12 * 1024 * 1024))
    refused = s.raises(sandbox.extract, dense, filetype.DOCX)
    s.check("…and so is one under the ceiling with an impossible ratio",
            isinstance(refused, sandbox.ExtractionRefused) and refused.code == "too_large", repr(refused))
    broken = work / "broken.pdf"
    broken.write_bytes(b"%PDF-1.4 not really a pdf")
    refused = s.raises(sandbox.extract, broken, "application/pdf")
    s.check("a broken file fails with a sentence for the uploader, not the parser's",
            isinstance(refused, sandbox.ExtractionRefused) and "pypdf" not in refused.message.lower()
            and str(work) not in refused.message, repr(refused))

    real = get_settings()
    limits = {k: getattr(real, k) for k in ("max_upload_pages", "max_extract_chars", "extract_timeout_seconds",
                                            "max_archive_uncompressed_mb")}
    original = sandbox.get_settings
    try:
        sandbox.get_settings = lambda: SimpleNamespace(**{**limits, "extract_timeout_seconds": 0.02})
        refused = s.raises(sandbox.extract, note, "text/plain")
        s.check("a read that overruns its time is stopped", isinstance(refused, sandbox.ExtractionRefused)
                and refused.code == "timeout", repr(refused))
        sandbox.get_settings = lambda: SimpleNamespace(**{**limits, "max_extract_chars": 100})
        got = sandbox.extract(note, "text/plain")
        s.check("text past the ceiling is cut, and says so", len(got.text) == 100 and got.truncated,
                (len(got.text), got.truncated))
    finally:
        sandbox.get_settings = original

    s.section("the ingest step uses it")
    from Backend.documents.service import extract_document

    token = set_context({"organization_id": firm.id, "organization_uid": firm.uid, "user_id": alice.id,
                         "user_uid": alice.uid, "user_email": alice.email})
    try:
        done = extract_document(html_uid)
        s.check("markup is stored but never read as a document", done["extraction_status"] == "empty"
                and done["chunks_created"] == 0, done)
        up = A.post("/documents/upload", files={"file": ("flood.pdf", pdf_with(9), "application/pdf")})
        done = extract_document(up.json()["document_uid"])
        s.check("a refused document is marked failed, in plain words", done["extraction_status"] == "failed"
                and "pages" in (done["parse_error"] or ""), done)
        up = A.post("/documents/upload", files={"file": ("note.txt", note.read_bytes(), "text/plain")})
        done = extract_document(up.json()["document_uid"])
        s.check("an ordinary document is read and chunked", done["extraction_status"] == "completed"
                and done["chunks_created"] >= 1, done)
    finally:
        reset_context(token)

    s.section("a profile photo is re-encoded")
    from PIL import Image

    photo = io.BytesIO()
    exif = Image.Exif()
    exif[0x010F] = f"FixtureCam-{fx.run}"
    exif[0x0110] = "Model-with-location"
    Image.new("RGB", (1600, 900), (40, 90, 160)).save(photo, format="JPEG", exif=exif)
    s.check("the test photo really carries metadata", f"FixtureCam-{fx.run}".encode() in photo.getvalue())
    P = api.as_user(alice)
    r = P.post("/account/avatar", files={"file": ("me.jpg", photo.getvalue(), "image/jpeg")})
    s.check("a photo is accepted", r.status_code == 200 and r.json().get("avatar_url"), r.text[:200])
    saved = fetch_one("SELECT avatar_path, avatar_mime FROM user_profiles WHERE user_id = %s", [alice.id])
    data = Path(saved["avatar_path"]).read_bytes()
    s.check("it is stored as a PNG", data.startswith(b"\x89PNG") and saved["avatar_mime"] == "image/png")
    s.check("…without the camera's metadata", f"FixtureCam-{fx.run}".encode() not in data
            and b"Model-with-location" not in data and not Image.open(io.BytesIO(data)).getexif())
    s.check("…and no larger than it will ever be shown", max(Image.open(io.BytesIO(data)).size) <= 1024)
    r = P.get(r.json()["avatar_url"])
    s.check("it is served typed, sandboxed and unsniffable", r.status_code == 200
            and r.headers["content-type"].startswith("image/png")
            and r.headers.get("x-content-type-options") == "nosniff"
            and "sandbox" in r.headers.get("content-security-policy", ""))
    r = P.post("/account/avatar", files={"file": ("me.png", HTML, "image/png")})
    s.check("markup declared as an image is refused", r.status_code == 400, r.status_code)
    r = P.post("/account/avatar", files={"file": ("me.png", PNG, "image/png")})
    s.check("a file that only starts like an image is refused", r.status_code == 400, r.status_code)
    s.check("…and the good photo is still there", Path(saved["avatar_path"]).is_file())
    P.delete("/account/avatar")
    s.check("removing the photo removes the file", not Path(saved["avatar_path"]).exists())
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    import shutil

    shutil.rmtree(work, ignore_errors=True)

s.finish(fx)
