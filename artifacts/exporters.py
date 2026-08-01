from __future__ import annotations

from pathlib import Path
from typing import Any

from Backend.config import get_settings
from Backend.utils.text import clean_title_for_filename


def export_markdown(title: str, content: str) -> Path:
    out_dir = get_settings().storage_path / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{clean_title_for_filename(title)}.md"
    path.write_text(content or "", encoding="utf-8")
    return path


def export_docx(title: str, content: str) -> Path:
    out_dir = get_settings().storage_path / "exports"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{clean_title_for_filename(title)}.docx"
    try:
        from docx import Document
        doc = Document()
        doc.add_heading(title, 0)
        for para in (content or "").split("\n"):
            doc.add_paragraph(para)
        doc.save(path)
        return path
    except Exception:
        # Fallback creates markdown if python-docx is not installed.
        return export_markdown(title, content)
