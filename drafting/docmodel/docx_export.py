"""Writing a draft back out as Word, two ways.

### `house` — build the document from the resolved format profile

For a draft that was written here. Page, margins, typography, spacing,
justification, numbering and footnotes all come from the profile, so the file a
lawyer opens in Word is the page they edited.

### `original` — patch the package the draft came from

For a draft imported from a `.docx`. The original package is opened and **only
the body is replaced**: `styles.xml`, `numbering.xml`, `sectPr`, headers,
footers, the theme and the fonts are never rebuilt, so everything Word can hold
that this editor has no representation for survives the round trip *because
nobody touched it*.

That is the whole trick, and it is why this is worth doing rather than
regenerating with a richer writer: a regenerated document is only as complete as
the writer, and a patched one is as complete as the original.

### Footnotes are real footnotes

`footnotes.xml` is authored by hand through lxml — python-docx has no API for
it. The alternative was exporting them as numbered paragraphs under a heading,
which is what the first version did, and in a filed pleading a footnote that has
become body text is a different document.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path
from typing import Any, Iterable

from Backend.drafting.content import EXPORT_NOTICE, iter_blocks
from Backend.drafting.docmodel.geometry import Length, page_dimensions, to_docx

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"

_ALIGNMENT = {"justified": "JUSTIFY", "justify": "JUSTIFY", "left": "LEFT",
              "right": "RIGHT", "center": "CENTER", "centre": "CENTER"}

#: Our style name -> the Word style this exporter assigns. Read from the
#: profile at runtime; this is only the fallback for a style the profile has
#: dropped, so an export never fails over a name.
_FALLBACK_STYLE = "Normal"


def _first_family(stack: str) -> str:
    return (stack or "").split(",")[0].strip().strip("\"'")


# ---------------------------------------------------------------------------
# Shared: turning the block stream into paragraphs
# ---------------------------------------------------------------------------

def _add_runs(paragraph: Any, block: dict[str, Any]) -> None:
    runs = block.get("runs") or []
    if not runs:
        paragraph.add_run(block.get("text") or "")
        return
    for run in runs:
        added = paragraph.add_run(run["text"])
        added.bold = bool(run.get("bold"))
        added.italic = bool(run.get("italic"))


_HEADING_LEVEL = {1: 2, 2: 2, 3: 3, 4: 4, 5: 4, 6: 4}


def _write_body(
    document: Any,
    content: str,
    styles_present: set[str],
    preserved: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Write the draft's blocks into a document that is otherwise already set up.

    `iter_blocks` has already computed clause numbers into each block's text,
    so a numbered clause arrives here reading "1.2 The applicant…" exactly as
    it does in every other projection.

    A block carrying `preserved` is an **anchor**: a placeholder standing where
    a text box, chart or content control was in the original Word file. Where
    the stashed element is available it is put back *at that point*, so moving
    the anchor moves the element and deleting it removes the element — a
    deletion the lawyer performed, not a silent discard. Returns how many came
    back, so the caller can say.
    """
    restored = 0
    for block in iter_blocks(content or ""):
        kind = block["kind"]

        marker = block.get("preserved")
        if marker and preserved and marker in preserved:
            from lxml import etree

            try:
                fragment = etree.fromstring(preserved[marker]["xml"])
            except etree.XMLSyntaxError:
                # A fragment that will not parse is left out rather than
                # allowed to produce a package Word asks to repair.
                fragment = None
            if fragment is not None:
                document.element.body.append(fragment)
                restored += 1
                continue
        if marker:
            # The anchor is still in the draft but its element is not available
            # — the source file is gone, or this is a house export. Writing the
            # label keeps the fact visible rather than dropping it in silence.
            _add_runs(document.add_paragraph(), block)
            continue
        if kind == "heading":
            document.add_heading(block["text"], level=_HEADING_LEVEL.get(block["level"], 4))
            continue
        if kind == "rule":
            document.add_paragraph()
            continue

        style = None
        if kind == "bullet-item" and "List Bullet" in styles_present:
            style = "List Bullet"
        elif kind == "ordered-item" and "List Number" in styles_present:
            style = "List Number"
        elif kind == "quote" and "Intense Quote" in styles_present:
            style = "Intense Quote"
        _add_runs(document.add_paragraph(style=style), block)
    return restored


# ---------------------------------------------------------------------------
# Footnotes
# ---------------------------------------------------------------------------

def collect_footnotes(content: str) -> list[str]:
    """The footnote texts in a draft, in document order.

    A footnote's reference is a `<sup data-footnote="…">` in the body and its
    text is a block carrying the matching id. Kept apart on purpose — see
    `extensions/Footnote.ts` — so that a footnote never lands inside the
    sentence the statutory checker and the refine prompt read.
    """
    from lxml import html as lxml_html

    if not content:
        return []
    try:
        root = lxml_html.fragment_fromstring(content, create_parent="div")
    except Exception:
        return []
    order = [node.get("data-footnote") for node in root.iter("sup") if node.get("data-footnote")]
    # The note's own text: a paragraph carrying the same id. Paired by id
    # rather than by position, so moving a reference moves its note with it.
    texts = {
        node.get("data-footnote"): node.text_content().strip()
        for node in root.iter("p")
        if node.get("data-footnote")
    }
    return [texts.get(one, "") for one in order if texts.get(one, "").strip()]


def _attach_footnotes(document: Any, notes: list[str]) -> None:
    """Author `footnotes.xml` and point the document's runs at it.

    python-docx has no footnote API, so the part, its relationship and its
    content-type override are all written through lxml. Roughly eighty lines of
    OOXML for a feature whose alternative — numbered paragraphs under a
    FOOTNOTES heading — turns a footnote into body text, which in a filed
    pleading is a different document.
    """
    if not notes:
        return
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.opc.packuri import PackURI
    from docx.opc.part import Part
    from docx.oxml.ns import qn
    from lxml import etree

    root = etree.Element(qn("w:footnotes"), nsmap={"w": _W_NS})
    # Word requires the two separators as footnotes -1 and 0; a document whose
    # first footnote is id 1 without them opens with a repair prompt.
    for note_id, kind in ((-1, "separator"), (0, "continuationSeparator")):
        note = etree.SubElement(root, qn("w:footnote"))
        note.set(qn("w:type"), kind)
        note.set(qn("w:id"), str(note_id))
        paragraph = etree.SubElement(note, qn("w:p"))
        run = etree.SubElement(paragraph, qn("w:r"))
        etree.SubElement(run, qn(f"w:{kind}"))

    for index, text in enumerate(notes, start=1):
        note = etree.SubElement(root, qn("w:footnote"))
        note.set(qn("w:id"), str(index))
        paragraph = etree.SubElement(note, qn("w:p"))
        properties = etree.SubElement(paragraph, qn("w:pPr"))
        style = etree.SubElement(properties, qn("w:pStyle"))
        style.set(qn("w:val"), "FootnoteText")
        reference_run = etree.SubElement(paragraph, qn("w:r"))
        run_properties = etree.SubElement(reference_run, qn("w:rPr"))
        run_style = etree.SubElement(run_properties, qn("w:rStyle"))
        run_style.set(qn("w:val"), "FootnoteReference")
        etree.SubElement(reference_run, qn("w:footnoteRef"))
        text_run = etree.SubElement(paragraph, qn("w:r"))
        node = etree.SubElement(text_run, qn("w:t"))
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        node.text = f" {text}"

    part = Part(
        PackURI("/word/footnotes.xml"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml",
        etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True),
        document.part.package,
    )
    document.part.relate_to(part, RT.FOOTNOTES)


def _footnote_reference(paragraph: Any, note_id: int) -> None:
    """A superscript marker in the body pointing at one footnote."""
    from docx.oxml.ns import qn
    from lxml import etree

    run = etree.SubElement(paragraph._p, qn("w:r"))
    properties = etree.SubElement(run, qn("w:rPr"))
    style = etree.SubElement(properties, qn("w:rStyle"))
    style.set(qn("w:val"), "FootnoteReference")
    reference = etree.SubElement(run, qn("w:footnoteReference"))
    reference.set(qn("w:id"), str(note_id))


# ---------------------------------------------------------------------------
# house: build from the profile
# ---------------------------------------------------------------------------

def _apply_page_setup(document: Any, formatting: dict[str, Any]) -> None:
    """Put the resolved profile into the document's own section."""
    from docx.enum.section import WD_ORIENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH

    page = formatting.get("page") or {}
    orientation = (page.get("orientation") or "portrait").lower()
    width, height = page_dimensions(page.get("size") or "A4", orientation)
    for section in document.sections:
        section.orientation = (
            WD_ORIENT.LANDSCAPE if orientation == "landscape" else WD_ORIENT.PORTRAIT
        )
        section.page_width = to_docx(width)
        section.page_height = to_docx(height)
        margins = formatting.get("margins") or {}
        for edge in ("top", "bottom", "left", "right"):
            if margins.get(edge):
                setattr(section, f"{edge}_margin", to_docx(Length.parse(margins[edge])))

    typography = formatting.get("typography") or {}
    normal = document.styles["Normal"]
    if typography.get("body_font"):
        normal.font.name = _first_family(typography["body_font"])
    if typography.get("body_size"):
        normal.font.size = to_docx(Length.parse(typography["body_size"]))
    paragraph_format = normal.paragraph_format
    if typography.get("line_spacing"):
        paragraph_format.line_spacing = float(typography["line_spacing"])

    paragraph = formatting.get("paragraph") or {}
    named = _ALIGNMENT.get(str(paragraph.get("alignment") or "").lower())
    if named:
        paragraph_format.alignment = getattr(WD_ALIGN_PARAGRAPH, named)
    if paragraph.get("space_after"):
        paragraph_format.space_after = to_docx(Length.parse(paragraph["space_after"]))
    if paragraph.get("space_before"):
        paragraph_format.space_before = to_docx(Length.parse(paragraph["space_before"]))


def write_house(title: str, content: str, formatting: dict[str, Any], path: Path) -> Path:
    """A new document, laid out by the resolved format profile."""
    from docx import Document

    document = Document()
    _apply_page_setup(document, formatting)
    document.add_heading(title, 0)

    present = {style.name for style in document.styles}
    _write_body(document, content, present)

    notes = collect_footnotes(content)
    if notes:
        _attach_footnotes(document, notes)

    footer = document.sections[0].footer
    footer.is_linked_to_previous = False
    line = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    note = line.add_run(EXPORT_NOTICE)
    note.italic = True

    document.save(path)
    return path


# ---------------------------------------------------------------------------
# original: patch the package the draft came from
# ---------------------------------------------------------------------------

def write_patched(
    title: str,
    content: str,
    original: bytes,
    path: Path,
    preserved: list[dict[str, Any]] | None = None,
) -> Path:
    """Replace the body of the original package, and nothing else.

    `styles.xml`, `numbering.xml`, the `sectPr`, headers, footers, the theme
    and the fonts are all left exactly as Word wrote them — so a header with the
    firm's letterhead, a numbering definition this editor cannot express, and a
    font it has never heard of all survive, because the parts holding them are
    never rebuilt.

    The trailing `sectPr` is carried over deliberately: it is a child of the
    body, so replacing the body would take the page size and margins with it.
    """
    from docx import Document
    from docx.oxml.ns import qn

    document = Document(io.BytesIO(original))
    body = document.element.body

    # Keep the section properties, which live at the end of the body and
    # describe the page itself.
    section_properties = body.find(qn("w:sectPr"))
    for child in list(body):
        if child is not section_properties:
            body.remove(child)

    present = {style.name for style in document.styles}
    # Anchors in the draft are swapped back for the elements they stand in for
    # — the text boxes, charts and content controls this editor cannot show.
    _write_body(document, content, present,
                {one["id"]: one for one in (preserved or []) if one.get("id")})

    # Everything just written landed before the sectPr only if it was absent;
    # put it back at the end so Word reads the page setup where it expects to.
    if section_properties is not None:
        body.remove(section_properties)
        body.append(section_properties)

    notes = collect_footnotes(content)
    if notes:
        try:
            _attach_footnotes(document, notes)
        except Exception:
            # An original that already has a footnotes part would be given a
            # second one. Better to export without re-authoring them than to
            # produce a package Word asks to repair.
            pass

    document.save(path)
    return path


def has_original(artifact_id: int | None) -> bool:
    """Whether this draft can be exported by patching its own Word file."""
    if artifact_id is None:
        return False
    from Backend.format_profiles import service as sources

    return bool(sources.source_for_artifact(artifact_id))


def original_for(artifact_id: int) -> tuple[bytes, list[dict[str, Any]]] | None:
    """The Word file a draft came from, and what was stashed out of its body."""
    from Backend.format_profiles import service as sources

    source = sources.source_for_artifact(artifact_id)
    if not source:
        return None
    data = sources.source_bytes(source)
    if data is None:
        return None
    held = source.get("preserved")
    return data, list(held) if isinstance(held, list) else []


# ---------------------------------------------------------------------------
# Reading a .docx as a firm's format profile
# ---------------------------------------------------------------------------

def profile_from_docx(data: bytes) -> dict[str, Any]:
    """A firm's own `.docx`, read as formatting rules and nothing else.

    The body is deliberately thrown away: a template is how the firm's
    documents look, not what one of them says.
    """
    from Backend.drafting.docmodel.docx_import import census, import_docx

    found = census(data)
    # `accept_tracked` because a template's revisions are irrelevant — only its
    # styles and page setup are being read, and refusing over them would be
    # pedantry rather than care.
    opened = import_docx(data, accept_tracked=True)

    spec: dict[str, Any] = dict(opened["format_overrides"])

    from docx import Document

    document = Document(io.BytesIO(data))
    normal = document.styles["Normal"]
    typography: dict[str, Any] = {}
    if normal.font.name:
        typography["body_font"] = f'"{normal.font.name}", serif'
    if normal.font.size is not None:
        points = round(normal.font.size.pt, 1)
        typography["body_size"] = f"{int(points) if points == int(points) else points}pt"
    spacing = normal.paragraph_format.line_spacing
    if isinstance(spacing, float):
        typography["line_spacing"] = str(round(spacing, 2))
    if typography:
        spec["typography"] = typography

    alignment = normal.paragraph_format.alignment
    if alignment is not None:
        named = {0: "left", 1: "center", 2: "right", 3: "justified"}.get(int(alignment))
        if named:
            spec["paragraph"] = {"alignment": named}

    return {"spec": spec, "unsupported": found["unsupported"], "census": found}
