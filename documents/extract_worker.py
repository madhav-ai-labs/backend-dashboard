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


def _pdf(path: Path, max_pages: int, max_chars: int) -> str:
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
        chunk = f"\n\n[Page {number}]\n{text}"
        parts.append(chunk)
        total += len(chunk)
        if max_chars and total >= max_chars:
            break
    return "".join(parts).strip()


def main(argv: list[str]) -> int:
    path, mime = Path(argv[1]), (argv[2] or None)
    max_pages, max_chars = int(argv[3]), int(argv[4])
    _limit_memory()
    try:
        if path.suffix.lower() == ".pdf" or mime == "application/pdf":
            text = _pdf(path, max_pages, max_chars)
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
