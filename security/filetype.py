"""What an uploaded file actually is.

The browser sends a filename and a `Content-Type`. Both are whatever the sender
wants them to be, and both used to be believed: the declared type was stored,
and the stored type was sent back as the `Content-Type` of an inline response.
An HTML file declared as `text/html` was therefore served as a page from the
API's own origin, where a script in it runs with the reader's session.

So the type is read from the bytes. `sniff()` returns the type the content
supports, the extension that type is stored under, and whether a browser may
render it in place. Three rules follow from that:

* The stored `mime_type` is the detected one, never the declared one.
* Only `INLINE_TYPES` are ever sent with `Content-Disposition: inline`. Those
  are formats a browser renders without running anything from the file.
* Executables are refused outright. Nothing in a legal workflow needs one, and
  storing one makes this service a place to host it.

Detection is deliberately small: the signatures of the formats the product
handles, and a text heuristic. An unrecognised binary is `application/
octet-stream`, which is only ever offered as a download.
"""
from __future__ import annotations

import io
import zipfile
from dataclasses import dataclass
from pathlib import PurePath

#: Types a browser may render in place. Nothing here can carry script that runs
#: in the serving origin: a PDF's own JavaScript is confined to the viewer.
INLINE_TYPES: frozenset[str] = frozenset({
    "application/pdf", "image/png", "image/jpeg", "text/plain",
})

OCTET = "application/octet-stream"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"

#: Extensions that are refused whatever the content looks like.
BLOCKED_EXTENSIONS: frozenset[str] = frozenset({
    ".exe", ".dll", ".com", ".scr", ".msi", ".msp", ".bat", ".cmd", ".ps1", ".psm1", ".vbs", ".vbe",
    ".js", ".jse", ".wsf", ".wsh", ".hta", ".jar", ".apk", ".app", ".dmg", ".sh", ".bash", ".lnk",
    ".reg", ".cpl", ".sys", ".elf",
})

_TEXT_EXTENSIONS = {
    ".txt": "text/plain", ".md": "text/plain", ".log": "text/plain",
    ".csv": "text/csv", ".json": "application/json", ".rtf": "application/rtf",
}

#: How much of a text file is examined for markup. Enough to see a doctype, a
#: root element or a script tag after a comment or a byte-order mark.
_MARKUP_WINDOW = 2048


class BlockedFile(ValueError):
    """The upload is a kind of file this service does not accept."""


@dataclass(frozen=True)
class Detected:
    mime: str
    extension: str
    #: A short family name, for logs and for the upload's metadata.
    kind: str

    @property
    def inline(self) -> bool:
        return self.mime in INLINE_TYPES


def _zip_kind(content: bytes) -> Detected:
    """An Office document is a zip with a known member; anything else is a zip."""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, OSError, ValueError):
        return Detected(OCTET, ".bin", "binary")
    if "word/document.xml" in names:
        return Detected(DOCX, ".docx", "docx")
    if "xl/workbook.xml" in names:
        return Detected(XLSX, ".xlsx", "xlsx")
    if "ppt/presentation.xml" in names:
        return Detected(PPTX, ".pptx", "pptx")
    return Detected("application/zip", ".zip", "archive")


def _looks_like_text(content: bytes) -> bool:
    sample = content[:8192]
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
        return True
    except UnicodeDecodeError:
        # A multi-byte character cut by the sample boundary is still text.
        try:
            sample[:-3].decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False


def _markup_kind(content: bytes) -> Detected | None:
    head = content[:_MARKUP_WINDOW].lstrip(b"\xef\xbb\xbf").lower()
    if b"<svg" in head:
        return Detected("image/svg+xml", ".svg", "svg")
    if any(token in head for token in (b"<!doctype html", b"<html", b"<script", b"<body", b"<iframe")):
        return Detected("text/html", ".html", "html")
    if head.lstrip().startswith(b"<?xml"):
        return Detected("application/xml", ".xml", "xml")
    return None


def sniff(content: bytes, filename: str | None = None) -> Detected:
    """The type the bytes support. Raises `BlockedFile` for an executable.

    The filename is consulted for two things only: refusing a blocked
    extension, and choosing between kinds of plain text. It never decides that
    a file is a PDF or an image.
    """
    suffix = PurePath(filename or "").suffix.lower()
    if suffix in BLOCKED_EXTENSIONS:
        raise BlockedFile("This type of file can't be uploaded.")

    head = content[:16]
    if head.startswith(b"MZ") or head.startswith(b"\x7fELF") or head[:4] in (
            b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe",
            b"\xca\xfe\xba\xbe"):
        raise BlockedFile("This type of file can't be uploaded.")

    if head.startswith(b"%PDF-"):
        return Detected("application/pdf", ".pdf", "pdf")
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return Detected("image/png", ".png", "image")
    if head.startswith(b"\xff\xd8\xff"):
        return Detected("image/jpeg", ".jpg", "image")
    if head.startswith((b"GIF87a", b"GIF89a")):
        return Detected("image/gif", ".gif", "image")
    if head.startswith(b"RIFF") and content[8:12] == b"WEBP":
        return Detected("image/webp", ".webp", "image")
    if head.startswith(b"PK\x03\x04"):
        return _zip_kind(content)
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        # The legacy Office container: .doc, .xls, .ppt, .msg.
        return Detected("application/x-ole-storage", suffix if suffix in (".doc", ".xls", ".ppt", ".msg") else ".ole",
                        "ole")
    if head.startswith(b"{\\rtf"):
        return Detected("application/rtf", ".rtf", "rtf")

    if _looks_like_text(content):
        markup = _markup_kind(content)
        if markup is not None:
            return markup
        return Detected(_TEXT_EXTENSIONS.get(suffix, "text/plain"),
                        suffix if suffix in _TEXT_EXTENSIONS else ".txt", "text")
    return Detected(OCTET, ".bin", "binary")


#: The response headers every stored file is served with. `nosniff` stops a
#: browser second-guessing the type; the sandbox means that even a file a
#: browser decided to render gets no script, no forms and no origin.
def response_headers(mime: str, *, disposition: str) -> dict[str, str]:
    headers = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}
    if disposition == "inline" and mime == "application/pdf":
        # A sandboxed PDF does not open in a browser's own viewer, and a PDF
        # has no access to the page it is shown in to begin with. So this one
        # type is only told not to be framed.
        headers["Content-Security-Policy"] = "frame-ancestors 'none'"
    else:
        headers["Content-Security-Policy"] = "sandbox; default-src 'none'; frame-ancestors 'none'"
    return headers


#: Types a browser would run or render as a document if it were ever shown one.
ACTIVE_TYPES: frozenset[str] = frozenset({
    "text/html", "application/xhtml+xml", "image/svg+xml", "application/xml", "text/xml",
    "application/javascript", "text/javascript",
})


def served_type(mime: str | None, *, disposition: str) -> str:
    """The `Content-Type` a stored file leaves with.

    A download of markup is sent as plain bytes. The disposition and the
    sandbox already stop it rendering; this is the third lock, for a client
    that honours neither.
    """
    mime = (mime or OCTET).split(";")[0].strip().lower()
    if disposition != "inline" and mime in ACTIVE_TYPES:
        return OCTET
    return mime


def safe_disposition(mime: str | None, *, download: bool) -> str:
    """`inline` only for a type a browser can show without running it."""
    if download or (mime or "") not in INLINE_TYPES:
        return "attachment"
    return "inline"
