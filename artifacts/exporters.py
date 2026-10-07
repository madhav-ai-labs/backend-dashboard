"""
Artifact exports, rendered from canonical HTML.

`workspace_artifacts.content` is canonical HTML (see `drafting/content.py`).
Markdown and DOCX are *export formats*, produced here at export time; neither is
storage, and nothing round-trips through them.

### What was wrong before

Both exporters treated `content` as plain text:

* `export_markdown` wrote it verbatim, so a `.md` file of any draft that had
  been autosaved was full of `<p>` and `<h2>` tags.
* `export_docx` did `content.split("\\n")`. Editor HTML contains no newlines at
  all, so **the entire pleading came out as a single DOCX paragraph** — no
  headings, no numbering, one unbroken wall of text with the tags still in it.

Neither showed up in a test because both suites only checked that a file was
produced.

### Where files go

Each export is written into its own new temporary directory (`export_dir`),
never a shared folder. A shared `storage/exports/<title>` let two exports of
drafts with the same title — in different organizations — overwrite and serve
each other's file, and kept every exported pleading on disk indefinitely. The
route that serves an export deletes its directory once the response is sent
(`remove_export`).
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from Backend.drafting.content import EXPORT_NOTICE, html_to_markdown, iter_blocks, to_plain_text
from Backend.utils.text import clean_title_for_filename


def export_dir() -> Path:
    """A fresh private directory for one export."""
    return Path(tempfile.mkdtemp(prefix="madhav-export-"))


def remove_export(path: Path) -> None:
    """Delete an export and the directory it was written into."""
    folder = Path(path).parent
    if folder.name.startswith("madhav-export-"):
        shutil.rmtree(folder, ignore_errors=True)


def export_markdown(title: str, content: str, out_dir: Path | None = None) -> Path:
    """Canonical HTML -> Markdown, converted at export time."""
    out_dir = out_dir or export_dir()
    path = out_dir / f"{clean_title_for_filename(title)}.md"
    # The notice closes the file, under a rule, the way the PDF's footer does.
    path.write_text(f"{html_to_markdown(content or '').rstrip()}\n\n---\n\n*{EXPORT_NOTICE}*\n", encoding="utf-8")
    return path


# HTML heading level -> Word heading level. Level 1 is reserved for the document
# title added above, so a body `<h1>` starts at 2 — otherwise a draft whose first
# heading is an `<h1>` would render as a second title.
_DOCX_HEADING_LEVEL = {1: 2, 2: 2, 3: 3, 4: 4, 5: 4, 6: 4}


def _add_runs(paragraph: Any, block: dict[str, Any]) -> None:
    """Write the block's text, preserving bold and italic spans."""
    runs = block.get("runs") or []
    if not runs:
        paragraph.add_run(block.get("text") or "")
        return
    for run in runs:
        added = paragraph.add_run(run["text"])
        added.bold = bool(run.get("bold"))
        added.italic = bool(run.get("italic"))


def export_docx(title: str, content: str, out_dir: Path | None = None) -> Path:
    """Canonical HTML -> DOCX, keeping the document's structure.

    Walks the block stream from `content.iter_blocks` so headings stay headings,
    lists stay lists and emphasis survives — the thing a lawyer opening the file
    in Word actually needs.
    """
    out_dir = out_dir or export_dir()
    path = out_dir / f"{clean_title_for_filename(title)}.docx"
    try:
        from docx import Document

        doc = Document()
        doc.add_heading(title, 0)
        for block in iter_blocks(content or ""):
            kind = block["kind"]
            if kind == "heading":
                doc.add_heading(block["text"], level=_DOCX_HEADING_LEVEL.get(block["level"], 4))
            elif kind == "bullet-item":
                _add_runs(doc.add_paragraph(style="List Bullet"), block)
            elif kind == "ordered-item":
                _add_runs(doc.add_paragraph(style="List Number"), block)
            elif kind == "quote":
                _add_runs(doc.add_paragraph(style="Intense Quote"), block)
            elif kind == "rule":
                doc.add_paragraph()
            else:
                _add_runs(doc.add_paragraph(), block)
        # In the page footer, so it is on every page and survives the body
        # being edited — and is one deliberate act to remove, not a stray line.
        footer = doc.sections[0].footer
        footer.is_linked_to_previous = False
        line = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
        note = line.add_run(EXPORT_NOTICE)
        note.italic = True
        doc.save(path)
        return path
    except Exception:
        # python-docx missing, or a style this template does not define. A
        # readable Markdown file beats a failed export.
        return export_markdown(title, content, out_dir)


def export_plain_text(title: str, content: str, out_dir: Path | None = None) -> Path:
    """The projection, for anything that wants the words and nothing else."""
    out_dir = out_dir or export_dir()
    path = out_dir / f"{clean_title_for_filename(title)}.txt"
    path.write_text(f"{to_plain_text(content or '').rstrip()}\n\n{EXPORT_NOTICE}\n", encoding="utf-8")
    return path
