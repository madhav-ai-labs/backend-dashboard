"""Text for pages that have none: whether this deployment can supply it.

    status()  -> {"available": bool, "engine": name | None, "reason": sentence}

A scanned document is pictures of pages. `pypdf` finds no text in it, and
nothing downstream can read what is not there. Optical character recognition
turns those pictures into text; this module says whether an engine for it is
installed here, and `extract_worker.py` uses one when it is.

Three things are needed, all local, and none ships with this service:

* the Tesseract program on the machine (`tesseract` on PATH);
* `pytesseract`, which calls it;
* `pypdfium2`, to turn a PDF page into a picture (`Pillow` is enough for an
  image that was uploaded as an image).

Nothing is sent anywhere to be read. There is deliberately no hosted-OCR
option: a page of a client's file is exactly what must not leave.

When any of the three is missing, OCR is simply off, and the rest is honest
about it: a page with no text is recorded as a page with no text
(`processing.pages_without_text`), the document's state is `partial` or
`no_text`, and nothing about it is reported as read. This path — an engine
present — has not been exercised on a machine that has one. Treat it as
unproven until it is.

`OCR_ENGINE` can switch it off (`off`) where an engine is installed but should
not be used. It cannot switch it on.
"""
from __future__ import annotations

import importlib.util
import os
import shutil
from typing import Any

ENGINE = "tesseract"


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def status() -> dict[str, Any]:
    """Whether a scanned page can be read here, and if not, what is missing."""
    # ⚠️ **`reason` is read by a lawyer, so it says what it means for their
    # paper, not what is missing from the machine.** It used to read "Scanned
    # pages cannot be read on this deployment: pytesseract, Pillow are not
    # installed" -- package names and the word "deployment" on the screen of
    # somebody reading a bail petition. What a lawyer needs to know is that a
    # scan holds no text to search and that typing it out is the way in.
    # `missing` carries the install detail for whoever runs the machine.
    if (os.environ.get("OCR_ENGINE") or "").strip().lower() in ("off", "none", "false", "0"):
        return {"available": False, "engine": None, "pdf": False, "missing": ["switched off"],
                "reason": "Reading text out of scans is switched off on this system."}
    missing = []
    if shutil.which("tesseract") is None:
        missing.append("the Tesseract program")
    if not _has("pytesseract"):
        missing.append("pytesseract")
    if not _has("PIL"):
        missing.append("Pillow")
    if missing:
        return {"available": False, "engine": None, "pdf": False, "missing": missing,
                "reason": "Text cannot be read out of a scan on this system."}
    pdf = _has("pypdfium2")
    return {"available": True, "engine": ENGINE, "pdf": pdf,
            "missing": [] if pdf else ["pypdfium2"],
            "reason": "" if pdf else "Text can be read out of a scanned image, but not out of a scanned PDF."}


def available() -> bool:
    return bool(status()["available"])
