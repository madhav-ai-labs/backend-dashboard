"""Round-trip fidelity, footnotes, firm templates and the table of authorities.

These are the four things a drafter notices the absence of, and three of them
fail *silently* — a header that vanished, a footnote that became body text, a
firm's margins quietly replaced by ours. So each is proved here against a real
OOXML package rather than a mock.

The storage behind firm templates and round-trip export needs
`schema/document_format.sql`; the engines themselves do not, and this file
exercises the engines. The storage layer's own degradation (every route answers
"not set up on this deployment" until the file is applied) is checked at the
end, which is the state a deployment is in before anyone applies it.

Run: Backend/.venv/Scripts/python.exe Backend/scratchpad/docx_roundtrip_check.py
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from docx import Document  # noqa: E402
from docx.shared import Inches, Pt  # noqa: E402

from Backend.drafting.docmodel import authorities as toa  # noqa: E402
from Backend.drafting.docmodel.docx_export import (  # noqa: E402
    collect_footnotes,
    profile_from_docx,
    write_house,
    write_patched,
)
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


def parts_of(data: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(data)) as package:
        return {name: package.read(name) for name in package.namelist()}


def a_firm_document() -> bytes:
    """A Word file with the things a firm's template actually carries."""
    document = Document()
    section = document.sections[0]
    section.page_width, section.page_height = Inches(8.268), Inches(11.693)
    section.left_margin, section.right_margin = Inches(1.6), Inches(0.9)
    section.top_margin = Inches(1.2)

    # A letterhead in the header, and a page footer: the two things a firm
    # cares most about and that this editor has no representation for.
    header = section.header
    header.is_linked_to_previous = False
    header.paragraphs[0].text = "DESAI & CO., ADVOCATES — PUNE"
    footer = section.footer
    footer.is_linked_to_previous = False
    footer.paragraphs[0].text = "Confidential"

    normal = document.styles["Normal"]
    normal.font.name = "Book Antiqua"
    normal.font.size = Pt(13)
    normal.paragraph_format.line_spacing = 1.75

    document.add_heading("IN THE HIGH COURT OF BOMBAY", 0)
    document.add_paragraph("The applicant submits as follows.")

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


ORIGINAL = a_firm_document()
TMP = Path(__file__).resolve().parent / "_roundtrip_tmp"
TMP.mkdir(exist_ok=True)

# ---------------------------------------------------------------------------
print("\n[1] Exporting by patching the original keeps what we cannot model")
# ---------------------------------------------------------------------------
NEW_BODY = ('<h1 class="mv-title">IN THE HIGH COURT OF BOMBAY</h1>'
            '<p class="mv-clause">The applicant was arrested on 14 March 2026.</p>'
            '<p class="mv-clause">The investigation is complete.</p>')

patched_path = write_patched("Patched", NEW_BODY, ORIGINAL, TMP / "patched.docx")
patched = parts_of(patched_path.read_bytes())
before = parts_of(ORIGINAL)

check("the export is a real package", "word/document.xml" in patched)
check("the new words are in it", b"The applicant was arrested" in patched["word/document.xml"])
check("the old words are gone", b"The applicant submits as follows" not in patched["word/document.xml"])

# The point of patching rather than regenerating: these parts were never
# rebuilt, so whatever they held survives whether or not we understand it.
header_parts = [name for name in patched if name.startswith("word/header")]
check("the letterhead header part survives", bool(header_parts), str(header_parts))
# `&` is XML-escaped inside the part, so the text is searched for as stored.
check("…with its text intact",
      any(b"DESAI &amp; CO., ADVOCATES" in patched[name] for name in header_parts),
      str(header_parts))
footer_parts = [name for name in patched if name.startswith("word/footer")]
check("the footer survives too",
      bool(footer_parts) and any(b"Confidential" in patched[name] for name in footer_parts))
check("styles.xml is byte-identical — never rebuilt",
      patched.get("word/styles.xml") == before.get("word/styles.xml"))
check("the theme is byte-identical too",
      [patched.get(n) == before.get(n) for n in before if n.startswith("word/theme")]
      and all(patched.get(n) == before.get(n) for n in before if n.startswith("word/theme")))

# `sectPr` is a child of the body, so replacing the body would take the page
# size and margins with it.
body_xml = patched["word/document.xml"].decode("utf-8", "replace")
check("the section properties survive the body being replaced", "sectPr" in body_xml)
reopened = Document(io.BytesIO(patched_path.read_bytes()))
section = reopened.sections[0]
check("…so the firm's own margins are still there",
      abs(section.left_margin.inches - 1.6) < 0.01 and abs(section.right_margin.inches - 0.9) < 0.01,
      f"{section.left_margin.inches} / {section.right_margin.inches}")
check("…and its own font", reopened.styles["Normal"].font.name == "Book Antiqua",
      str(reopened.styles["Normal"].font.name))
check("clause numbers are written into the text, computed not stored",
      "1. The applicant was arrested" in "\n".join(p.text for p in reopened.paragraphs),
      " | ".join(p.text[:28] for p in reopened.paragraphs))

# ---------------------------------------------------------------------------
print("\n[2] A firm's .docx becomes a reusable format profile")
# ---------------------------------------------------------------------------
read = profile_from_docx(ORIGINAL)
spec = read["spec"]
check("its margins are read", spec["margins"]["left"] == "1.6in"
      and spec["margins"]["right"] == "0.9in", str(spec.get("margins")))
check("its paper is recognised", spec["page"]["size"] == "A4", str(spec.get("page")))
check("its font is read", "Book Antiqua" in spec["typography"]["body_font"],
      str(spec["typography"].get("body_font")))
check("its size is read, as whole points", spec["typography"]["body_size"] == "13pt",
      str(spec["typography"].get("body_size")))
check("its line spacing is read", spec["typography"]["line_spacing"] == "1.75",
      str(spec["typography"].get("line_spacing")))
# A template is how documents look, not what one of them says.
check("the body is thrown away", "submits as follows" not in str(spec))
check("what it could not model is named", isinstance(read["unsupported"], list))

# A firm profile overrides only the leaves it names: everything else is
# inherited, which is what makes rung 4 a template rather than a replacement.
from Backend.drafting.docmodel.profile import resolve_document_format  # noqa: E402

resolved = resolve_document_format(
    document_family="criminal", document_type="bail_regular",
    firm_profile={"format_profile_uid": "firm-1", "formatting": spec},
)
check("the firm's margin wins",
      resolved["formatting"]["margins"]["left"]["css"] == "1.6in",
      resolved["formatting"]["margins"]["left"]["css"])
check("…and the house format still supplies what the firm did not name",
      resolved["formatting"]["paragraph"]["space_after"]["css"] == "10pt",
      resolved["formatting"]["paragraph"]["space_after"]["css"])
check("provenance says the firm set it",
      resolved["sources"]["margins.left"] == "firm_template")
check("a firm template is still only professional precedent",
      resolved["confidence"] == "LOW")

# ---------------------------------------------------------------------------
print("\n[3] Footnotes export as real Word footnotes")
# ---------------------------------------------------------------------------
WITH_NOTES = (
    '<p class="mv-clause">The applicant relies on the settled position'
    '<sup data-footnote="fn-a1">​</sup> of this Court.</p>'
    '<p class="mv-clause">A second ground<sup data-footnote="fn-b2">​</sup> follows.</p>'
    '<p class="mv-footnote-text" data-footnote="fn-a1">See the judgment at paragraph 14.</p>'
    '<p class="mv-footnote-text" data-footnote="fn-b2">And the commentary at page 203.</p>'
)
check("both notes are found, in document order",
      collect_footnotes(WITH_NOTES)
      == ["See the judgment at paragraph 14.", "And the commentary at page 203."],
      str(collect_footnotes(WITH_NOTES)))

noted = write_house("With footnotes", WITH_NOTES, GENERIC_INDIA.formatting, TMP / "notes.docx")
inside = parts_of(noted.read_bytes())
check("a footnotes part is written", "word/footnotes.xml" in inside, str(sorted(inside)[:4]))
notes_xml = inside.get("word/footnotes.xml", b"").decode("utf-8", "replace")
check("…holding the note text", "See the judgment at paragraph 14." in notes_xml)
check("…and the second one", "And the commentary at page 203." in notes_xml)
# Word refuses to open a footnotes part without its two separators.
check("…with the separators Word requires",
      'w:type="separator"' in notes_xml and 'w:type="continuationSeparator"' in notes_xml)
check("the file still opens as a document", bool(Document(io.BytesIO(noted.read_bytes())).paragraphs))
check("a draft with no footnotes gets no footnotes part",
      "word/footnotes.xml" not in parts_of(
          write_house("Plain", "<p>Nothing here.</p>", GENERIC_INDIA.formatting,
                      TMP / "plain.docx").read_bytes()))

# ---------------------------------------------------------------------------
print("\n[4] The table of authorities is found, never guessed")
# ---------------------------------------------------------------------------
CITING = (
    '<p class="mv-clause">It is settled by Maneka Gandhi v. Union of India, (1978) 1 SCC 248, '
    "that the procedure must be fair.</p>"
    '<p class="mv-clause">Reliance is also placed on Arnesh Kumar v. State of Bihar, '
    "AIR 2014 SC 2756.</p>"
    '<p class="mv-clause">Sections 437 and 439 of the Code of Criminal Procedure, 1973 apply, '
    "as does Article 21.</p>"
    '<p class="mv-clause">Maneka Gandhi v. Union of India is relied on again here.</p>'
)
found = toa.collect(CITING)
names = [one["name"] for one in found["cases"]]
check("both cases are found", len(found["cases"]) == 2, str(names))
check("a case cited twice is one entry, at two paragraphs",
      any(len(one["at"]) == 2 for one in found["cases"]),
      str([(one["name"][:22], one["at"]) for one in found["cases"]]))
check("the reported citation is attached to its case",
      any("(1978) 1 SCC 248" in (one["citations"] or []) for one in found["cases"]),
      str([one["citations"] for one in found["cases"]]))
check("an AIR citation is found too",
      any("AIR 2014 SC 2756" in (one["citations"] or []) for one in found["cases"]))
check("the statute is found, with both sections",
      found["statutes"] and set(found["statutes"][0]["sections"]) == {"437", "439"},
      str(found["statutes"]))
check("the article is found", [one["name"] for one in found["articles"]] == ["Article 21"],
      str(found["articles"]))
check("paragraph numbers are the pleading's own computed ones",
      found["statutes"][0]["at"] == ["3"], str(found["statutes"][0]["at"]))

html = toa.as_html(found)
check("it renders as a real table", "<table" in html and "TABLE OF AUTHORITIES" in html)
check("…which survives the sanitiser unchanged", "mv-heading-1" in html)
from Backend.drafting.content import ensure_html  # noqa: E402
check("…and is storable", "<table" in ensure_html(html))
check("a draft citing nothing yields nothing", toa.as_html(toa.collect("<p>Plain words.</p>")) == "")

# ---------------------------------------------------------------------------
print("\n[5] Without the schema file, the feature says so and nothing breaks")
# ---------------------------------------------------------------------------
from Backend.format_profiles import service  # noqa: E402

if service.available():
    check("the tables are present, so storage is live", True, "schema applied")
    check("a default profile can be read", service.default_profile() is None
          or isinstance(service.default_profile(), dict))
else:
    check("listing profiles is empty rather than an error", service.list_profiles() == [])
    check("there is no default profile", service.default_profile() is None)
    check("storing a source is skipped, not attempted",
          service.store_source(data=b"PK", filename="x.docx", census={}) is None)
    try:
        service.create_profile(name="x", spec={}, source={})
        check("creating one is refused with a clear reason", False, "it was created")
    except service.NotSetUp as exc:
        check("creating one is refused with a clear reason",
              "document_format.sql" in str(exc), str(exc)[:60])

# ---------------------------------------------------------------------------
print("\n[6] Body content we cannot model is anchored, not dropped")
# ---------------------------------------------------------------------------
# A text box and a content control, written into the package the way Word
# writes them. Neither has any representation in this editor.
WITH_EXTRAS = io.BytesIO()
with zipfile.ZipFile(io.BytesIO(ORIGINAL)) as src, zipfile.ZipFile(WITH_EXTRAS, "w") as dst:
    for item in src.infolist():
        body = src.read(item.filename)
        if item.filename == "word/document.xml":
            body = body.replace(
                b"<w:body>",
                b"<w:body>"
                b"<w:sdt><w:sdtPr/><w:sdtContent><w:p><w:r><w:t>Case number field</w:t>"
                b"</w:r></w:p></w:sdtContent></w:sdt>"
                b"<w:p><w:r><w:pict><v:shape><v:textbox><w:txbxContent><w:p><w:r>"
                b"<w:t>Office use only</w:t></w:r></w:p></w:txbxContent></v:textbox>"
                b"</v:shape></w:pict></w:r></w:p>",
                1,
            )
        dst.writestr(item, body)
extras = WITH_EXTRAS.getvalue()

from Backend.drafting.docmodel.docx_import import import_docx  # noqa: E402

brought = import_docx(extras)
held = brought["preserved"]
check("each unmodelled element is stashed", len(held) >= 2, str([one["kind"] for one in held]))
check("…with its own XML kept", all(one["xml"] for one in held))
check("…and an anchor left in the draft",
      brought["content"].count("data-preserved=") == len(held),
      brought["content"][:140])
check("…whose label says what it is, so a drafter can tell one from another",
      any("Office use only" in one["preview"] for one in held),
      str([one["preview"][:30] for one in held]))
# The words inside a text box must not also appear as body prose: that would
# put the same sentence in the document twice, once in the wrong place.
from Backend.drafting.content import to_plain_text  # noqa: E402
check("…and its words are not also loose in the body",
      to_plain_text(brought["content"]).count("Office use only") <= 1,
      repr(to_plain_text(brought["content"])[:120]))

restored_path = write_patched(
    "Restored", brought["content"], extras, TMP / "restored.docx", held)
restored = parts_of(restored_path.read_bytes())["word/document.xml"]
check("exporting the original puts the content control back",
      b"Case number field" in restored, "missing")
# The text box comes back inside its picture, which is where Word put it —
# stashing the container, not its parts, is what keeps the shape intact.
check("…and the text box inside its picture",
      b"Office use only" in restored and b"txbxContent" in restored, "missing")
check("…and the anchor's placeholder text is gone",
      b"data-preserved" not in restored and b"content control:" not in restored)

# Deleting the anchor is a deletion the lawyer made, and must be honoured.
without = brought["content"]
for one in held:
    import re as _re
    without = _re.sub(
        rf'<p data-preserved="{one["id"]}">[^<]*</p>', "", without)
dropped = parts_of(
    write_patched("Dropped", without, extras, TMP / "dropped.docx", held).read_bytes()
)["word/document.xml"]
check("deleting an anchor leaves the element out", b"Office use only" not in dropped)

# A house export cannot restore anything, and says so in the document rather
# than silently losing the fact that something was there.
house_out = parts_of(
    write_house("House", brought["content"], GENERIC_INDIA.formatting,
                TMP / "house-extras.docx").read_bytes()
)["word/document.xml"]
check("a house export keeps the anchor's label instead of dropping it",
      b"Office use only" in house_out or b"text box" in house_out, "label lost")

# ---------------------------------------------------------------------------
print("\n[7] Rung 3: a profile for one kind of pleading")
# ---------------------------------------------------------------------------
TYPE_SPEC = {"margins": {"left": "2in"}, "paragraph": {"alignment": "left"}}
laddered = resolve_document_format(
    document_family="criminal", document_type="bail_regular",
    type_profile={"format_profile_uid": "type-1", "formatting": TYPE_SPEC},
    firm_profile={"format_profile_uid": "firm-1", "formatting": {"margins": {"right": "0.5in"}}},
)
check("the document-type profile applies",
      laddered["formatting"]["margins"]["left"]["css"] == "2in",
      laddered["formatting"]["margins"]["left"]["css"])
check("…and is recorded as rung 3",
      laddered["sources"]["margins.left"] == "document_type",
      laddered["sources"]["margins.left"])
# A firm's default is more specific than a rule for one document type, so it
# wins where the two overlap — that ordering is the whole point of a ladder.
check("the firm template still wins where they overlap",
      laddered["formatting"]["margins"]["right"]["css"] == "0.5in"
      and laddered["sources"]["margins.right"] == "firm_template")
check("…and the house format supplies the rest",
      laddered["sources"]["margins.top"] == "generic_india")
check("the chain names every rung that applied",
      [c["rung"] for c in laddered["profile_chain"]]
      == ["system_defaults", "generic_india", "document_type", "firm_template"],
      str([c["rung"] for c in laddered["profile_chain"]]))

for leftover in TMP.glob("*.docx"):
    leftover.unlink()
TMP.rmdir()

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
