"""Reading an uploaded file without trusting it.

A PDF or a DOCX is a program for its parser. A hostile one can be a few
kilobytes that expand to gigabytes, declare a million pages, or drive the
parser into a loop. Extraction used to run in a worker thread of the API, which
has no way to stop a thread: one bad upload held a heavy slot until the process
restarted.

Three guards, each for one of those:

* **Before parsing**, a zip-based document (DOCX) is inspected without being
  expanded. Its declared uncompressed size and member count are read from the
  archive directory, and anything implausible is refused.
* **While parsing**, the work happens in a child process
  (`documents/extract_worker.py`) with a timeout. The parent kills it when the
  timer runs out.
* **After parsing**, the text is cut at a ceiling, and the caller is told it
  was cut rather than left to assume it has the whole document.

`ExtractionRefused` carries a sentence written for the uploader. It never
carries a parser's own message, which names internal paths.
"""
from __future__ import annotations

import os
import subprocess
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

from Backend.config import get_settings

_PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: A zip member list longer than this is not a document.
MAX_ARCHIVE_MEMBERS = 5000
#: Uncompressed-to-compressed ratio above which a large archive is a bomb.
MAX_ARCHIVE_RATIO = 150


class ExtractionRefused(Exception):
    """The file will not be read. `code` is stable; `message` is for the user."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Extracted:
    text: str
    truncated: bool


def inspect_archive(path: Path) -> None:
    """Refuse a zip-based document that would expand beyond what a document is."""
    limit = int(get_settings().max_archive_uncompressed_mb) * 1024 * 1024
    try:
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
    except (zipfile.BadZipFile, OSError):
        raise ExtractionRefused("unreadable", "This document could not be opened.") from None
    if len(members) > MAX_ARCHIVE_MEMBERS:
        raise ExtractionRefused("too_large", "This document has too many parts to process.")
    expanded = sum(m.file_size for m in members)
    packed = sum(m.compress_size for m in members) or 1
    if expanded > limit:
        raise ExtractionRefused("too_large", "This document expands to more than can be processed.")
    if expanded > 10 * 1024 * 1024 and expanded / packed > MAX_ARCHIVE_RATIO:
        raise ExtractionRefused("too_large", "This document expands to more than can be processed.")


def _child_environment() -> dict[str, str]:
    """Only what a Python process needs to start. No database credentials, no keys."""
    keep = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR", "LANG", "LC_ALL", "HOME", "USERPROFILE")
    env = {k: v for k, v in os.environ.items() if k.upper() in keep}
    env["PYTHONPATH"] = str(_PROJECT_ROOT)
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def extract(path: Path, mime: str | None = None) -> Extracted:
    """The document's text, read in a child process under the configured limits."""
    s = get_settings()
    path = Path(path)
    if path.suffix.lower() in {".docx", ".xlsx", ".pptx", ".zip"} or (mime or "").startswith(
            "application/vnd.openxmlformats"):
        inspect_archive(path)

    max_chars = int(s.max_extract_chars)
    command = [sys.executable, "-m", "Backend.documents.extract_worker", str(path), mime or "",
               str(int(s.max_upload_pages)), str(max_chars)]
    from Backend.documents import ocr

    if ocr.available():
        # The child reads pages that have no text layer, on this machine. The
        # flag is only ever set when an engine is installed.
        command.append("ocr")
    try:
        done = subprocess.run(command, capture_output=True, timeout=float(s.extract_timeout_seconds),
                              cwd=str(_PROJECT_ROOT), env=_child_environment(), check=False)
    except subprocess.TimeoutExpired:
        raise ExtractionRefused("timeout", "This document took too long to read and was stopped.") from None
    if done.returncode == 2:
        raise ExtractionRefused("too_many_pages",
                                f"This document has more than {int(s.max_upload_pages)} pages.")
    if done.returncode != 0:
        raise ExtractionRefused("unreadable", "This document could not be read.")
    text = done.stdout.decode("utf-8", errors="replace")
    return Extracted(text=text, truncated=bool(max_chars) and len(text) >= max_chars)
