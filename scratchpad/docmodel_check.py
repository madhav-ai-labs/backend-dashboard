"""The document model: clause numbering, tracked changes, and Word import.

Three engines that turn structure into something a lawyer can rely on, and each
of which fails *quietly* if it fails at all — a number that stops renumbering,
a deletion that cannot be rejected, a text box that silently did not come
across. None of those announce themselves, so each is checked here rather than
discovered in a filed pleading.

Run: Backend/.venv/Scripts/python.exe Backend/scratchpad/docmodel_check.py
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from docx import Document  # noqa: E402
from docx.enum.text import WD_ALIGN_PARAGRAPH  # noqa: E402
from docx.shared import Inches, Pt, RGBColor  # noqa: E402

from Backend.drafting import content as C  # noqa: E402
from Backend.drafting.docmodel.docx_import import (  # noqa: E402
    DocxImportError,
    DocxImportRefused,
    census,
    import_docx,
)
from Backend.drafting.docmodel.numbering import Counter, format_counter  # noqa: E402
from Backend.drafting.format_spec import GENERIC_INDIA  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"  PASS  {name}" + (f" -- {detail}" if detail else ""))
    else:
        FAIL += 1
        print(f"  FAIL  {name} -- {detail}")


# ---------------------------------------------------------------------------
print("\n[1] Counters count the way a pleading does")
# ---------------------------------------------------------------------------
check("decimal", format_counter(3, "decimal") == "3")
check("lower alpha, past z", format_counter(1, "lower-alpha") == "a"
      and format_counter(27, "lower-alpha") == "aa")
check("lower roman", format_counter(4, "lower-roman") == "iv"
      and format_counter(9, "lower-roman") == "ix")

scheme = GENERIC_INDIA.formatting["numbering"]["schemes"]["legal_decimal"]
counter = Counter(scheme)
sequence = [counter.next_label(0), counter.next_label(1), counter.next_label(1),
            counter.next_label(2), counter.next_label(0), counter.next_label(1),
            counter.next_label(3), counter.next_label(4)]
check("1, 1.1, 1.2, 1.2.1, 2, 2.1, (a), (i)",
      sequence == ["1.", "1.1", "1.2", "1.2.1", "2.", "2.1", "(a)", "(i)"], str(sequence))
again = Counter(scheme)
restart = [again.next_label(0), again.next_label(1), again.next_label(1),
           again.next_label(0), again.next_label(1)]
check("a new clause restarts its sub-clauses", restart[-1] == "2.1", str(restart))

# ---------------------------------------------------------------------------
print("\n[2] A clause stores its level, never its number")
# ---------------------------------------------------------------------------
DOC = ('<p class="mv-clause">The applicant was arrested.</p>'
       '<p class="mv-subclause">He has clean antecedents.</p>'
       '<p class="mv-clause">The investigation is complete.</p>')
stored = C.ensure_html(DOC)
check("the style class survives the save", stored.count("mv-clause") == 2, stored[:70])
check("the level marker survives too",
      "data-level" in C.ensure_html('<p class="mv-clause" data-level="2">x</p>'))
check("no number is anywhere in the document", not any(c.isdigit() for c in stored), stored)
check("a class outside the vocabulary is dropped",
      "class" not in C.ensure_html('<p class="evil">x</p>'))
check("one style per block, never two",
      C.ensure_html('<p class="mv-clause mv-body">x</p>') == '<p class="mv-clause">x</p>')

# ---------------------------------------------------------------------------
print("\n[3] …but every projection puts the number back")
# ---------------------------------------------------------------------------
# This is the part that matters: `refine` scopes an edit by a pleading's own
# paragraph number and `statutory` extracts from the same words. Numbering that
# lived only in CSS would hand them a document with no paragraph 7 in it.
plain = C.to_plain_text(stored)
check("plain text is numbered",
      plain.startswith("1. The applicant") and "1.1 He has clean" in plain
      and "2. The investigation" in plain, repr(plain))
blocks = list(C.iter_blocks(stored))
check("iter_blocks is numbered, so the DOCX export is too",
      blocks[0]["text"].startswith("1.") and blocks[2]["text"].startswith("2."),
      str([b["text"][:12] for b in blocks]))
check("…and each block carries its computed number",
      [b.get("number") for b in blocks] == ["1.", "1.1", "2."],
      str([b.get("number") for b in blocks]))
shorter = ('<p class="mv-clause">The applicant was arrested.</p>'
           '<p class="mv-clause">The investigation is complete.</p>')
check("deleting a clause renumbers the rest, with no edit",
      "2. The investigation" in C.to_plain_text(C.ensure_html(shorter)))

# ---------------------------------------------------------------------------
print("\n[4] A draft written before clause styles is untouched")
# ---------------------------------------------------------------------------
legacy = "<p>1. It is submitted.</p><p>2. And further.</p>"
check("no class means no numbering pass",
      C.to_plain_text(C.ensure_html(legacy)) == "1. It is submitted.\n\n2. And further.")
check("…and the stored markup is byte-identical", C.ensure_html(legacy) == legacy)

# ---------------------------------------------------------------------------
print("\n[5] A tracked change is kept, so it can be rejected")
# ---------------------------------------------------------------------------
TRACKED = ('<p>The applicant <del data-author="A. Desai" data-at="2026-11-12">was arrested</del>'
           '<ins data-author="A. Desai" data-at="2026-11-12">was detained</ins> on 14 March.</p>')
kept = C.ensure_html(TRACKED)
check("the insertion survives", "<ins" in kept and "was detained" in kept)
check("the deletion survives, words and all", "<del" in kept and "was arrested" in kept)
check("the author and date survive",
      'data-author="A. Desai"' in kept and 'data-at="2026-11-12"' in kept)
check("saving twice changes nothing", C.ensure_html(kept) == kept)
check("a date that is not a date is dropped",
      "data-at" not in C.ensure_html('<ins data-at="yesterday">x</ins>'))
check("an author carrying markup is dropped",
      "data-author" not in C.ensure_html('<ins data-author="<script>">x</ins>'))

# ---------------------------------------------------------------------------
print("\n[6] …and kept out of everything a model reads")
# ---------------------------------------------------------------------------
# A sentence the lawyer has struck through is not part of what the document
# says. Handing it to the statutory checker or the refine prompt would have
# Madhav reason about words the author has removed.
reads = C.to_plain_text(kept)
check("the insertion is read", "was detained" in reads, repr(reads))
check("the deletion is NOT read", "was arrested" not in reads, repr(reads))
check("and the sentence still reads correctly",
      reads == "The applicant was detained on 14 March.", repr(reads))
tail = C.to_plain_text(C.ensure_html(
    '<p>Alpha <del data-author="X" data-at="2026-11-12">beta</del> gamma.</p>'))
check("the text after a deletion appears exactly once", tail.count("gamma") == 1, repr(tail))
check("a tracked rewrite hashes as the text it now reads",
      C.content_version(kept)
      == C.content_version(C.ensure_html("<p>The applicant was detained on 14 March.</p>")))


# ---------------------------------------------------------------------------
print("\n[7] A Word document opens, with its formatting")
# ---------------------------------------------------------------------------
def a_word_document() -> bytes:
    """Shaped like something a lawyer would really send."""
    doc = Document()
    section = doc.sections[0]
    section.page_width, section.page_height = Inches(8.268), Inches(11.693)
    section.left_margin, section.right_margin = Inches(1.75), Inches(0.75)

    doc.add_heading("IN THE COURT OF SESSIONS AT PUNE", 0)
    doc.add_heading("BAIL APPLICATION NO. 12 OF 2026", 1)

    para = doc.add_paragraph()
    para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    para.paragraph_format.left_indent = Inches(0.5)
    para.add_run("It is most respectfully submitted ").bold = True
    run = para.add_run("that the applicant was arrested.")
    run.italic = True
    run.font.size = Pt(14)
    run.font.color.rgb = RGBColor(0x1A, 0x3D, 0x8F)

    doc.add_paragraph("No person shall be deprived of liberty.", style="Intense Quote")
    table = doc.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "Date"
    table.cell(0, 1).text = "Event"
    table.cell(1, 0).text = "14 Mar 2026"
    table.cell(1, 1).text = "Arrest"
    doc.add_paragraph("WHEREFORE, IT IS MOST RESPECTFULLY PRAYED.")

    buffer = io.BytesIO()
    doc.save(buffer)
    return buffer.getvalue()


word = a_word_document()
opened = import_docx(word)
html = opened["content"]
check("the heading became a title", "<h1" in html and "IN THE COURT" in html)
check("bold survived", "<strong>It is most respectfully submitted" in html)
check("italic survived", "<em>" in html)
check("the font size survived, as a whole number of points", "font-size: 14pt" in html, html[:0])
check("the colour survived", "color: #1a3d8f" in html.lower())
check("the quote became a blockquote", "<blockquote" in html and "deprived of liberty" in html)
check("the table came across with a header", "<table" in html and "<th>" in html)
check("alignment survived", "text-align: justify" in html)
check("the indent survived", "margin-left: 0.5in" in html)
check("document order is kept",
      html.index("blockquote") < html.index("<table") < html.index("WHEREFORE"))
check("it went through the sanitiser like every other write",
      "Intense Quote" not in html and "<script" not in html.lower())

# ---------------------------------------------------------------------------
print("\n[8] Its page setup is carried, not pasted into the body")
# ---------------------------------------------------------------------------
overrides = opened["format_overrides"]
check("A4 portrait was recognised",
      overrides["page"] == {"size": "A4", "orientation": "portrait"}, str(overrides.get("page")))
check("the asymmetric margins came across",
      overrides["margins"]["left"] == "1.75in" and overrides["margins"]["right"] == "0.75in",
      str(overrides["margins"]))

# ---------------------------------------------------------------------------
print("\n[9] Never silently discard")
# ---------------------------------------------------------------------------
report = opened["report"]
check("the package was counted", report["elements"] > 20 and len(report["parts"]) > 5,
      f"{report['elements']} kinds in {len(report['parts'])} parts")
check("unsupported content is a named list, not a silence",
      isinstance(report["unsupported"], list))

revised = io.BytesIO()
with zipfile.ZipFile(io.BytesIO(word)) as src, zipfile.ZipFile(revised, "w") as dst:
    for item in src.infolist():
        body = src.read(item.filename)
        if item.filename == "word/document.xml":
            body = body.replace(
                b"<w:body>",
                b'<w:body><w:p><w:ins w:id="1" w:author="X" w:date="2026-01-01T00:00:00Z">'
                b"<w:r><w:t>added</w:t></w:r></w:ins></w:p>", 1)
        dst.writestr(item, body)
tracked_docx = revised.getvalue()

check("a revision is seen", census(tracked_docx)["has_tracked_changes"] is True)
try:
    import_docx(tracked_docx)
    check("a document with tracked changes is refused", False, "imported anyway")
except DocxImportRefused as exc:
    check("a document with tracked changes is refused, with something to do about it",
          "Accept or reject them in Word" in str(exc))
# Runs inside `w:ins` are nested, and `Paragraph.runs` does not return them —
# importing with that list dropped the text without a word.
check("…and imports when the lawyer says so, keeping the accepted text",
      "added" in import_docx(tracked_docx, accept_tracked=True)["content"])

for bad, why in ((b"hello", "a file that is not a zip"),
                 (b"PK\x03\x04garbage", "a zip that is not a Word document")):
    try:
        import_docx(bad)
        check(f"{why} is refused", False, "accepted")
    except DocxImportError:
        check(f"{why} is refused", True)

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
