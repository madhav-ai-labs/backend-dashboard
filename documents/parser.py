from __future__ import annotations

from pathlib import Path


def parse_text_file(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def parse_pdf(path: Path) -> str:
    try:
        from pypdf import PdfReader
    except Exception as exc:
        raise RuntimeError("PDF parsing requires pypdf. Install with: pip install pypdf") from exc
    reader = PdfReader(str(path))
    pages = []
    for i, page in enumerate(reader.pages, start=1):
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        pages.append(f"\n\n[Page {i}]\n{text}")
    return "".join(pages).strip()


def parse_docx(path: Path) -> str:
    try:
        from docx import Document
    except Exception as exc:
        raise RuntimeError("DOCX parsing requires python-docx. Install with: pip install python-docx") from exc
    doc = Document(str(path))
    return "\n".join(p.text for p in doc.paragraphs).strip()


def extract_text(path: Path, mime_type: str | None = None) -> str:
    suffix = path.suffix.lower()
    if suffix == ".pdf" or mime_type == "application/pdf":
        return parse_pdf(path)
    if suffix in {".docx"} or mime_type in {"application/vnd.openxmlformats-officedocument.wordprocessingml.document"}:
        return parse_docx(path)
    if suffix in {".txt", ".md", ".csv", ".json"} or (mime_type or "").startswith("text/"):
        return parse_text_file(path)
    try:
        return parse_text_file(path)
    except Exception:
        return ""
