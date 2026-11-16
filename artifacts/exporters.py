"""Artifact exports, rendered from canonical HTML.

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

### What was wrong after that, and is fixed here

Measured 12 Nov 2026, and neither was visible from the product:

1. **Every DOCX this app had ever produced was US Letter.** `python-docx`'s
   default template is 8.5x11in, `export_docx` never set a page size, and
   `GENERIC_INDIA_v2026` has declared A4 the whole time. The margins matched only
   by coincidence — Word's own default happens to be the 1in/1.25in the profile
   asks for. The font, size, line spacing and justification never arrived at all,
   so a pleading opened in Word in Calibri 11pt, single-spaced, ragged-right.
   `_apply_page_setup` is now the one place a profile reaches the file.

2. **A failed DOCX export silently returned a Markdown file.** The old
   `except Exception: return export_markdown(...)` meant the `.docx` button could
   hand back a `.md`, with HTTP 200, and no test could tell: a fidelity check
   would have been passing against a document that was never a DOCX. A format
   this deployment cannot produce now raises `ExportUnavailable`, and a genuine
   failure propagates. Nothing is substituted in silence.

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
from Backend.drafting.docmodel.geometry import Length, page_dimensions, to_docx
from Backend.utils.text import clean_title_for_filename

# Whether this deployment can write a DOCX at all. Probed once, at import, the
# way `drafting/pdf_export.py` probes WeasyPrint — so an absent library is a
# startup fact a health check can report, not a surprise at the moment a lawyer
# presses Export.
try:  # pragma: no cover - exercised by the absence case, not the present one
    from docx import Document as _Document

    DOCX_AVAILABLE = True
except Exception:  # pragma: no cover
    _Document = None  # type: ignore[assignment]
    DOCX_AVAILABLE = False


class ExportUnavailable(RuntimeError):
    """A format this deployment cannot produce.

    Raised rather than quietly answered with another format: a `.docx` request
    that returns a `.md` is a wrong answer dressed as a right one.
    """

    def __init__(self, fmt: str, reason: str) -> None:
        super().__init__(reason)
        self.fmt = fmt
        self.reason = reason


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


# How a draft becomes Word now lives in `drafting/docmodel/docx_export.py`:
# the page setup, the block walk, the run formatting and the footnote authoring
# are all there, used by both the house writer and the one that patches an
# imported package. Keeping a second copy here is the drift class this repo
# keeps getting caught by — two writers that agree today and not in a month.


def export_docx_for(
    title: str,
    content: str,
    *,
    artifact_id: int | None = None,
    formatting: dict[str, Any] | None = None,
    fidelity: str = "auto",
    out_dir: Path | None = None,
) -> tuple[Path, str]:
    """A draft as Word, by whichever route keeps most of it.

    `original` patches the `.docx` the draft was imported from: only the body
    is replaced, so `styles.xml`, `numbering.xml`, the `sectPr`, headers,
    footers, the theme and the fonts all survive — not because this code
    understands them, but because nothing rebuilds them.

    `house` builds a new document from the resolved format profile.

    `auto` takes the original where there is one. Returns the path and which
    route was taken, so the caller can say so rather than leave a lawyer
    guessing why two exports of the same draft differ.
    """
    if not DOCX_AVAILABLE:
        raise ExportUnavailable(
            "docx", "This deployment cannot write a Word file: python-docx is not installed."
        )

    from Backend.drafting.docmodel import docx_export

    out_dir = out_dir or export_dir()
    path = out_dir / f"{clean_title_for_filename(title)}.docx"

    if fidelity in ("auto", "original") and artifact_id is not None:
        original = docx_export.original_for(artifact_id)
        if original is not None:
            data, preserved = original
            return (
                docx_export.write_patched(title, content, data, path, preserved),
                "original",
            )
        if fidelity == "original":
            raise ExportUnavailable(
                "docx",
                "This draft was not opened from a Word file, so there is no original to keep. "
                "Export it in the house format instead.",
            )

    if formatting is None:
        from Backend.drafting.format_spec import GENERIC_INDIA

        formatting = GENERIC_INDIA.formatting
    return docx_export.write_house(title, content, formatting, path), "house"


def export_docx(
    title: str,
    content: str,
    out_dir: Path | None = None,
    formatting: dict[str, Any] | None = None,
) -> Path:
    """Canonical HTML -> DOCX in the house format.

    Kept for the callers that only want a file and have no artifact to look up
    an original for. The writing itself lives in `docmodel.docx_export`: two
    copies of "turn blocks into Word paragraphs" is the drift class this repo
    keeps getting caught by.
    """
    path, _ = export_docx_for(title, content, formatting=formatting,
                              fidelity="house", out_dir=out_dir)
    return path


def export_plain_text(title: str, content: str, out_dir: Path | None = None) -> Path:
    """The projection, for anything that wants the words and nothing else."""
    out_dir = out_dir or export_dir()
    path = out_dir / f"{clean_title_for_filename(title)}.txt"
    path.write_text(f"{to_plain_text(content or '').rstrip()}\n\n{EXPORT_NOTICE}\n", encoding="utf-8")
    return path
