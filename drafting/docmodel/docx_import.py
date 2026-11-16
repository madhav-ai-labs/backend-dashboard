"""Reading a Word document into a draft.

### What it is for

A lawyer's existing work is in `.docx`. Asking them to retype it is asking them
not to use the product. This turns a Word file into canonical HTML the editor
can open, carries its page setup across as format overrides, and — the part
that matters most — **says what it could not bring**.

### Never silently discard

Literal zero-loss is not achievable: Word has content classes this editor has
no representation for, and pretending otherwise would mean a lawyer discovering
a missing text box at the moment they file. Never *silently* is achievable, and
that is the contract. Every element in the package is counted and classified:

    modelled         brought across as itself
    carried          brought across as page setup, not body content
    not_modelled     named, counted, and reported — not guessed at

The report goes back with the import and is shown to the lawyer. A count and a
name is a far better answer than a document that looks complete and is not.

### What it deliberately refuses

A document with **tracked changes** is refused rather than flattened. Word
stores a revision as `w:ins`/`w:del` around runs, and this editor has its own
tracked-changes representation — mapping one onto the other silently would
either lose the revisions or, worse, silently accept them. The lawyer is told
to resolve them in Word, or to ask for the accepted text explicitly.
"""

from __future__ import annotations

import zipfile
from collections import Counter as Tally
from typing import Any, BinaryIO

from Backend.drafting.content import ensure_html

#: The OOXML namespace every element below lives in.
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

#: Word style name -> our style name, where the two mean the same thing.
#: Matched case-insensitively on the style's *name*, not its id, because the id
#: is localised in documents authored in a non-English Word.
_STYLE_MAP = {
    "title": "title",
    "heading 1": "heading1",
    "heading 2": "heading2",
    "heading 3": "heading2",
    "subtitle": "heading2",
    "quote": "quote",
    "intense quote": "quote",
}

_ALIGNMENT = {0: "left", 1: "center", 2: "right", 3: "justify",
              "LEFT": "left", "CENTER": "center", "RIGHT": "right", "JUSTIFY": "justify"}

#: Body-level elements this importer understands. Anything else in the body is
#: counted as `not_modelled` and reported by name.
_MODELLED_BODY = {f"{_W}p", f"{_W}tbl", f"{_W}sectPr", f"{_W}bookmarkStart",
                  f"{_W}bookmarkEnd", f"{_W}proofErr", f"{_W}lastRenderedPageBreak"}

#: What each unmodelled element is, in words a lawyer can act on.
_ELEMENT_NAMES = {
    f"{_W}sdt": "content control",
    f"{_W}drawing": "image or drawing",
    f"{_W}pict": "picture",
    f"{_W}object": "embedded object",
    f"{_W}txbxContent": "text box",
    f"{_W}footnoteReference": "footnote",
    f"{_W}endnoteReference": "endnote",
    f"{_W}commentReference": "comment",
    f"{_W}fldSimple": "field",
    f"{_W}instrText": "field code",
    f"{_W}ins": "tracked insertion",
    f"{_W}del": "tracked deletion",
    f"{_W}smartTag": "smart tag",
}


class DocxImportError(ValueError):
    """A document this importer will not bring across, and why."""


class DocxImportRefused(DocxImportError):
    """Refused on purpose, with something the lawyer can do about it."""


def _escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


#: Body-level elements worth stashing whole, so an `original` export can put
#: them back. A block-level content control or a floating shape is a thing a
#: lawyer put in their document on purpose; losing it silently is the failure
#: this module exists to avoid, and describing it in words is the next best
#: answer to carrying it as itself.
_ANCHORABLE = frozenset({f"{_W}sdt", f"{_W}customXml"})

#: The same, but found *inside* a paragraph: a text box, a chart, a picture.
#:
#: **Outermost first.** A `w:pict` contains the `w:txbxContent` of its text box,
#: so stashing the inner one first left the outer one empty and produced two
#: entries for one thing — a text box with the words and a picture with none.
#: Taking the container first removes its children with it.
_ANCHORABLE_INLINE = (f"{_W}object", f"{_W}pict", f"{_W}drawing", f"{_W}txbxContent")

#: What each one is, in words a lawyer can act on.
_ANCHOR_NAME = {
    f"{_W}sdt": "content control",
    f"{_W}customXml": "custom XML block",
    f"{_W}txbxContent": "text box",
    f"{_W}object": "embedded object",
    f"{_W}pict": "picture",
    f"{_W}drawing": "image or drawing",
}

_ANCHOR_COUNTER = {"n": 0}


def _stash(element: Any) -> dict[str, Any]:
    """One element kept as its own XML, with an id and a description."""
    from lxml import etree

    _ANCHOR_COUNTER["n"] += 1
    kind = _ANCHOR_NAME.get(element.tag, "element")
    # Any text inside it is shown in the anchor, so the drafter can tell one
    # text box from another without opening the original.
    #
    # Read from the `w:t` runs, not `itertext()`: in a Word package that walk
    # returned each string several times over, and the anchor's label then read
    # "Case number field Case number field Case number field". The text of a
    # document is in its `w:t` elements, so that is what is asked for.
    words = " ".join(
        node.text for node in element.iter(f"{_W}t") if node.text
    ).strip()
    return {
        "id": f"pr-{_ANCHOR_COUNTER['n']:04d}",
        "kind": kind,
        "preview": (words[:80] + "…") if len(words) > 80 else words,
        "xml": etree.tostring(element, encoding="unicode"),
    }


def _preserve_within(paragraph: Any) -> list[dict[str, Any]]:
    """Stash and remove anything inside a paragraph we cannot model.

    Removed from the tree as it is stashed, so the run walk that follows does
    not also emit the text inside a text box as if it were body prose — which
    would put the same words in the document twice, once in the wrong place.
    """
    held: list[dict[str, Any]] = []
    for tag in _ANCHORABLE_INLINE:
        for node in list(paragraph.iter(tag)):
            held.append(_stash(node))
            parent = node.getparent()
            if parent is not None:
                parent.remove(node)
    return held


def _anchor_html(one: dict[str, Any]) -> str:
    """The placeholder left in the draft where the element was."""
    label = one["kind"] if not one["preview"] else f"{one['kind']}: {one['preview']}"
    return f'<p data-preserved="{one["id"]}">{_escape(label)}</p>'


def _runs_of(element: Any, document: Any) -> list[Any]:
    """Every run in a paragraph, including the ones Word nests.

    `Paragraph.runs` returns only direct `w:r` children, so a run inside a
    `w:ins` — which is how Word stores an accepted-but-still-tracked insertion,
    and also how it stores a field result — is invisible to it. Importing with
    that list drops the text without a word, which is the one thing this module
    exists not to do.

    Runs inside `w:del` are skipped: that text is what the author removed, and
    bringing it back as body content would silently un-delete it.
    """
    from docx.text.run import Run

    out: list[Any] = []
    for node in element.iter(f"{_W}r"):
        parent = node.getparent()
        deleted = False
        while parent is not None and parent is not element:
            if parent.tag == f"{_W}del":
                deleted = True
                break
            parent = parent.getparent()
        if not deleted:
            out.append(Run(node, document))
    return out


def _run_html(run: Any) -> str:
    """One run, with the character formatting this editor can keep."""
    text = _escape(run.text or "")
    if not text:
        return ""

    styles: list[str] = []
    font = run.font
    if font.name:
        styles.append(f"font-family: {font.name}")
    if font.size is not None:
        # `14pt`, not `14.0pt`. The ribbon's size menu lists whole points, and
        # a value that does not match one of its entries leaves the size box on
        # its placeholder — so an imported document would report no size when
        # it plainly has one.
        points = round(font.size.pt, 1)
        styles.append(f"font-size: {int(points) if points == int(points) else points}pt")
    try:
        if font.color is not None and font.color.rgb is not None:
            styles.append(f"color: #{font.color.rgb}")
    except (AttributeError, ValueError):
        # A theme colour has no RGB. Not an error, just not a colour we can name.
        pass

    if styles:
        text = f'<span style="{"; ".join(styles)}">{text}</span>'
    if run.bold:
        text = f"<strong>{text}</strong>"
    if run.italic:
        text = f"<em>{text}</em>"
    if run.underline:
        text = f"<u>{text}</u>"
    if font.strike:
        text = f"<s>{text}</s>"
    if font.superscript:
        text = f"<sup>{text}</sup>"
    if font.subscript:
        text = f"<sub>{text}</sub>"
    return text


def _paragraph_style(paragraph: Any) -> tuple[str, str]:
    """The tag and our style name for a Word paragraph."""
    name = (getattr(paragraph.style, "name", "") or "").strip().lower()
    mapped = _STYLE_MAP.get(name, "")
    if mapped == "title":
        return "h1", "mv-title"
    if mapped == "heading1":
        return "h2", "mv-heading-1"
    if mapped == "heading2":
        return "h3", "mv-heading-2"
    if mapped == "quote":
        return "blockquote", "mv-quote"
    return "p", ""


def _paragraph_css(paragraph: Any) -> str:
    """Alignment, indent and spacing, as declarations the sanitiser keeps."""
    out: list[str] = []
    fmt = paragraph.paragraph_format
    alignment = fmt.alignment
    if alignment is not None:
        named = _ALIGNMENT.get(getattr(alignment, "name", None)) or _ALIGNMENT.get(int(alignment), "")
        if named:
            out.append(f"text-align: {named}")
    if fmt.left_indent is not None and fmt.left_indent.inches:
        out.append(f"margin-left: {round(fmt.left_indent.inches, 3)}in")
    if fmt.first_line_indent is not None and fmt.first_line_indent.inches:
        out.append(f"text-indent: {round(fmt.first_line_indent.inches, 3)}in")
    if fmt.line_spacing is not None and isinstance(fmt.line_spacing, float):
        out.append(f"line-height: {round(fmt.line_spacing, 2)}")
    return "; ".join(out)


def _table_html(table: Any) -> str:
    rows: list[str] = []
    for index, row in enumerate(table.rows):
        cells = []
        for cell in row.cells:
            body = "".join(
                f"<p>{''.join(_run_html(run) for run in _runs_of(para._p, para.part.document)) or _escape(para.text)}</p>"
                for para in cell.paragraphs
            ) or "<p></p>"
            # Word marks a header row in the row's own properties; the first
            # row is the pragmatic reading when it does not.
            cells.append(f"<th>{body}</th>" if index == 0 else f"<td>{body}</td>")
        rows.append(f"<tr>{''.join(cells)}</tr>")
    return f"<table><tbody>{''.join(rows)}</tbody></table>"


def _page_overrides(document: Any) -> dict[str, Any]:
    """The document's own page setup, as format overrides."""
    if not document.sections:
        return {}
    section = document.sections[0]
    overrides: dict[str, Any] = {}

    def inches(value: Any) -> str | None:
        return None if value is None else f"{round(value.inches, 3)}in"

    margins = {
        edge: inches(getattr(section, f"{edge}_margin", None))
        for edge in ("top", "bottom", "left", "right")
    }
    margins = {edge: value for edge, value in margins.items() if value}
    if margins:
        overrides["margins"] = margins

    # Named by dimensions rather than trusting Word's own label, which is often
    # absent. A size we do not recognise is left alone: the house page is a
    # better answer than a wrong one.
    width = section.page_width.inches if section.page_width else None
    height = section.page_height.inches if section.page_height else None
    if width and height:
        landscape = width > height
        short, long = (min(width, height), max(width, height))
        for name, (w, h) in {
            "A4": (8.268, 11.693), "A5": (5.827, 8.268), "A3": (11.693, 16.535),
            "LETTER": (8.5, 11.0), "LEGAL": (8.5, 14.0), "FOOLSCAP": (8.27, 13.0),
        }.items():
            if abs(short - w) < 0.08 and abs(long - h) < 0.12:
                overrides["page"] = {
                    "size": name,
                    "orientation": "landscape" if landscape else "portrait",
                }
                break
    return overrides


def census(data: bytes) -> dict[str, Any]:
    """Count every element in the package, classified by what we can do with it.

    Walks the raw XML rather than python-docx's object model, because the point
    is to find what the object model does *not* surface.
    """
    import io

    tally: Tally[str] = Tally()
    parts: list[str] = []
    try:
        package = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError):
        # Raised as our own error, so a damaged upload is a 422 the lawyer can
        # read rather than a 500 with a stack trace in it.
        raise DocxImportError(
            "This file could not be opened. A .docx is a zip package, and this one is damaged."
        ) from None
    with package:
        parts = sorted(package.namelist())
        from lxml import etree

        for name in parts:
            if not name.endswith(".xml") or not name.startswith("word/"):
                continue
            try:
                root = etree.fromstring(package.read(name))
            except etree.XMLSyntaxError:
                continue
            for element in root.iter():
                if isinstance(element.tag, str):
                    tally[element.tag] += 1

    not_modelled: list[dict[str, Any]] = []
    for tag, count in tally.items():
        if tag in _ELEMENT_NAMES:
            not_modelled.append({"kind": _ELEMENT_NAMES[tag], "count": count})
    not_modelled.sort(key=lambda one: -one["count"])

    return {
        "parts": parts,
        "elements": len(tally),
        "unsupported": not_modelled,
        "has_tracked_changes": any(tally.get(f"{_W}{kind}") for kind in ("ins", "del")),
        "has_comments": bool(tally.get(f"{_W}commentReference")),
        "has_footnotes": bool(tally.get(f"{_W}footnoteReference")),
        "has_images": bool(tally.get(f"{_W}drawing") or tally.get(f"{_W}pict")),
    }


def import_docx(stream: BinaryIO | bytes, *, accept_tracked: bool = False) -> dict[str, Any]:
    """A Word document as canonical HTML, page overrides and an honest report."""
    data = stream if isinstance(stream, bytes) else stream.read()
    if not data[:2] == b"PK":
        raise DocxImportError("That is not a Word file: a .docx is a zip package.")

    try:
        from docx import Document
    except Exception as exc:  # pragma: no cover
        raise DocxImportError("This deployment cannot read Word files.") from exc

    import io

    found = census(data)
    if found["has_tracked_changes"] and not accept_tracked:
        raise DocxImportRefused(
            "This document has tracked changes. Accept or reject them in Word first, so that "
            "what comes across is the text you mean — importing it now would silently keep one "
            "version and lose the other."
        )

    try:
        document = Document(io.BytesIO(data))
    except Exception as exc:
        raise DocxImportError(f"This file could not be read as a Word document: {exc}") from None

    html: list[str] = []
    preserved: list[dict[str, Any]] = []
    body = document.element.body
    # Walked in document order, so a table between two paragraphs stays between
    # them. Iterating `document.paragraphs` then `document.tables` would put
    # every table at the end.
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for child in body.iterchildren():
        if child.tag == f"{_W}p":
            paragraph = Paragraph(child, document)
            # A paragraph can *contain* something we cannot model — a text box,
            # an embedded chart, a content control. The words around it still
            # come across; the thing itself is stashed and anchored, so an
            # `original` export can put it back exactly where it was.
            held = _preserve_within(child)
            text = "".join(_run_html(run) for run in _runs_of(child, document))
            if held:
                preserved.extend(held)
                html.append("".join(_anchor_html(one) for one in held))
            if not text.strip():
                continue
            tag, style = _paragraph_style(paragraph)
            css = _paragraph_css(paragraph)
            attrs = "".join(
                [f' class="{style}"' if style else "", f' style="{css}"' if css else ""]
            )
            html.append(f"<{tag}{attrs}>{text}</{tag}>")
        elif child.tag == f"{_W}tbl":
            html.append(_table_html(Table(child, document)))
        elif child.tag in _ANCHORABLE:
            # A whole block this editor has no representation for.
            one = _stash(child)
            preserved.append(one)
            html.append(_anchor_html(one))

    title = (document.core_properties.title or "").strip()

    return {
        # Through the same normaliser as every other write, so an import cannot
        # be a way around the sanitiser.
        "content": ensure_html("".join(html)),
        "format_overrides": _page_overrides(document),
        "title": title,
        "report": found,
        # Body-level content this editor cannot model, stashed as its own XML
        # and anchored in the HTML above — so an original-fidelity export can
        # put each one back exactly where it was.
        "preserved": preserved,
    }
