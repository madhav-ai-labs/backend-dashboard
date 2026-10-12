"""The child process that reads an uploaded file.

Run as `python -m Backend.documents.extract_worker <path> <mime> <max_pages>
<max_chars>` by `documents/sandbox.py`. It exists so that a document which
makes a parser hang, loop or eat memory takes down this process — which the
parent kills on a timer — and not a worker thread of the API, which cannot be
killed at all.

It imports the parsers and nothing else from this codebase: no settings, no
database, no credentials. Its whole output is the extracted text on stdout.

Exit codes:
    0  text written (possibly empty)
    2  the document has more pages than allowed
    3  the document could not be parsed
"""
from __future__ import annotations

import sys
from pathlib import Path

TOO_MANY_PAGES = 2
PARSE_FAILED = 3


def _limit_memory() -> None:
    """A ceiling on address space, where the platform has one to set."""
    try:
        import resource  # POSIX only
    except ImportError:
        return
    ceiling = 2 * 1024 * 1024 * 1024
    try:
        resource.setrlimit(resource.RLIMIT_AS, (ceiling, ceiling))
    except (ValueError, OSError):
        pass


def _own_marker(text: str) -> str:
    """A page whose own text has a line that looks like our page marker must not
    be able to move the pages after it: "page 3" in a source has to mean page 3."""
    import re

    return re.sub(r"(?m)^\[Page (\d+)([^\]\n]*)\]", r"(Page \1\2)", text)


def _ocr_image(image) -> str:
    """Text of one picture of a page, read by Tesseract on this machine."""
    import pytesseract

    return pytesseract.image_to_string(image) or ""


def _ocr_pdf_page(path: Path, index: int) -> str:
    import pypdfium2

    document = pypdfium2.PdfDocument(str(path))
    try:
        return _ocr_image(document[index].render(scale=2.0).to_pil())
    finally:
        document.close()


def _pdf(path: Path, max_pages: int, max_chars: int, ocr: bool = False) -> str:
    from pypdf import PdfReader

    reader = PdfReader(str(path))
    if max_pages and len(reader.pages) > max_pages:
        raise OverflowError(len(reader.pages))
    parts: list[str] = []
    total = 0
    for number, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        marker = f"[Page {number}]"
        if ocr and not text.strip():
            # A page with no text layer: a picture of a page. Read it, and say
            # in the marker that it was read that way.
            try:
                text = _ocr_pdf_page(path, number - 1)
            except Exception:
                text = ""
            if text.strip():
                marker = f"[Page {number} · OCR]"
        chunk = f"\n\n{marker}\n{_own_marker(text)}"
        parts.append(chunk)
        total += len(chunk)
        if max_chars and total >= max_chars:
            break
    return "".join(parts).strip()


def main(argv: list[str]) -> int:
    path, mime = Path(argv[1]), (argv[2] or None)
    max_pages, max_chars = int(argv[3]), int(argv[4])
    # Set by the parent only when an OCR engine is installed (`documents/ocr.py`).
    ocr = len(argv) > 5 and argv[5] == "ocr"
    _limit_memory()
    try:
        if path.suffix.lower() == ".pdf" or mime == "application/pdf":
            text = _pdf(path, max_pages, max_chars, ocr)
        elif ocr and (mime or "").startswith("image/"):
            from PIL import Image

            with Image.open(str(path)) as image:
                found = _ocr_image(image)
            text = f"[Page 1 · OCR]\n{_own_marker(found)}" if found.strip() else ""
        else:
            from Backend.documents.parser import extract_text

            text = extract_text(path, mime)
    except OverflowError:
        return TOO_MANY_PAGES
    except Exception as exc:
        sys.stderr.write(type(exc).__name__)
        return PARSE_FAILED
    if max_chars:
        text = text[:max_chars]
    sys.stdout.buffer.write(text.encode("utf-8", errors="replace"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
