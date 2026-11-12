"""Canonical-HTML checks: the invariant, and the two exports it repairs.

The invariant is one sentence — **`workspace_artifacts.content` is always HTML**
— and everything else is a projection off it. This suite exists because the
column previously held markdown at generation and HTML after the first
autosave, and every server-side reader was written for one and handed the other.

The visible symptom was the Insights panel reporting "Section not found: Court &
Case Header" against a draft that plainly had one. The quiet ones were both
exports: `.md` files full of `<p>` tags, and a DOCX containing the entire
pleading as a single paragraph.

Needs the database for the boundary checks; self-cleaning.

    python Backend/scratchpad/content_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the jobs this suite's requests become are removed at exit

from Backend.artifacts import service as artifacts  # noqa: E402
from Backend.artifacts.exporters import export_docx, export_markdown  # noqa: E402
from Backend.db import execute, fetch_all, init_pool  # noqa: E402
from Backend.drafting import content as C, refine  # noqa: E402
from Backend.drafting.pdf_export import _build_pdf_html  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


MARKDOWN = """## COURT & CASE HEADER

**SESSIONS COURT, PUNE**

---

### 1. FACTS OF THE CASE

1. The applicant resides at [ADDRESS] and is *aged* 34 years.
2. FIR No. 123/2026 was registered at Shivajinagar Police Station.

- a bulleted point
- another one

> A quoted passage.

| Head | Value |
| --- | --- |
| Court | Sessions |
"""

TITLE = "Content check draft"
init_pool()
created: list[str] = []


def cleanup() -> int:
    rows = fetch_all("SELECT artifact_uid::text AS u FROM workspace_artifacts WHERE title = %s", [TITLE])
    if rows:
        execute(
            "DELETE FROM notifications WHERE entity_type = 'workspace_artifact' AND entity_uid = ANY(%s)",
            [[r["u"] for r in rows]],
        )
        execute("DELETE FROM workspace_artifacts WHERE title = %s", [TITLE])
    return len(rows)


try:
    cleanup()
    html = C.markdown_to_html(MARKDOWN)

    print("\n[1] Markdown becomes real markup, not punctuation in a document")
    for label, needle in [
        ("headings", "<h2>"), ("sub-headings", "<h3>"), ("bold", "<strong>"),
        ("italic", "<em>"), ("ordered lists", "<ol>"), ("bulleted lists", "<ul>"),
        ("blockquotes", "<blockquote>"), ("rules", "<hr"), ("tables", "<table>"),
    ]:
        check(f"{label} convert", needle in html)
    check("no literal ** survives", "**" not in html)
    check("no literal --- survives", "---" not in html)
    check("placeholders are untouched", "[ADDRESS]" in html)

    print("\n[2] `ensure_html` is the single, idempotent normaliser")
    check("markdown is converted", C.is_html(C.ensure_html(MARKDOWN)))
    check("HTML passes through unchanged", C.ensure_html(html) == html.strip())
    check("and is stable on a second pass", C.ensure_html(C.ensure_html(html)) == C.ensure_html(html))
    check("prose mentioning < is not mistaken for markup",
          not C.is_html("The claim is valued at < Rs 5,00,000 and is maintainable."))
    check("empty input is empty, not an error", C.ensure_html(None) == "" and C.ensure_html("") == "")

    print("\n[3] The plain-text projection keeps paragraph boundaries")
    text = C.to_plain_text(html)
    check("blocks are separated, not run together", "PUNE\n" in text, repr(text[:60]))
    check("no tags leak into the projection", "<" not in text)
    check("malformed HTML still yields text", C.to_plain_text("<p>unclosed") == "unclosed")
    check("an empty document is empty", C.to_plain_text("") == "")

    print("\n[4] Structure — what kills the false 'Section not found'")
    parts = C.sections(html)
    check("real headings are found", [p["heading"] for p in parts]
          == ["COURT & CASE HEADER", "1. FACTS OF THE CASE"], str([p["heading"] for p in parts]))
    check("the wrapper is not its own section", all(p["heading"] for p in parts))
    check("body text is attributed to its heading",
          "SESSIONS COURT, PUNE" in parts[0]["text"])
    check("a nested block is not counted twice",
          parts[-1]["text"].count("A quoted passage") == 1)
    check("a document with no headings still yields one section",
          len(C.sections("<p>Just a paragraph.</p>")) == 1)

    print("\n[5] `content_version` keys a review to the text, not the markup")
    check("stable across whitespace",
          C.content_version(html) == C.content_version(html.replace("><", ">\n<")))
    check("changed by a real edit",
          C.content_version(html) != C.content_version(html.replace("34", "35")))

    print("\n[6] Markdown export converts at export time")
    md_path = export_markdown(TITLE, html)
    md = md_path.read_text(encoding="utf-8")
    check("no tags in the .md file", "<p>" not in md and "<h2>" not in md and "<li>" not in md)
    check("headings survive", "## COURT & CASE HEADER" in md, md.splitlines()[0] if md else "")
    check("lists survive", "1. The applicant resides" in md)
    check("bold survives", "**SESSIONS COURT, PUNE**" in md)
    check("placeholders are NOT escaped", "[ADDRESS]" in md and "\\[" not in md)
    md_path.unlink(missing_ok=True)

    print("\n[7] DOCX export keeps the document's structure")
    dx = export_docx(TITLE, html)
    from docx import Document  # noqa: E402

    doc = Document(dx)
    paras = [(p.style.name, p.text) for p in doc.paragraphs if p.text.strip()]
    check("more than one paragraph -- this was the whole pleading in one",
          len(paras) > 4, f"{len(paras)} paragraphs")
    check("headings are headings", any(s.startswith("Heading") for s, _ in paras),
          str(sorted({s for s, _ in paras})))
    check("numbered items are a numbered list", any(s == "List Number" for s, _ in paras))
    check("bulleted items are a bulleted list", any(s == "List Bullet" for s, _ in paras))
    check("bold survives as a run",
          any(r.bold for p in doc.paragraphs for r in p.runs))
    check("no tags leak into the text", not any("<" in t for _, t in paras))
    dx.unlink(missing_ok=True)

    print("\n[8] PDF renders the markup rather than printing it")
    pdf_html = _build_pdf_html(TITLE, html, court="Sessions Court, Pune")
    check("the body is injected as markup", "<h2>COURT &amp; CASE HEADER</h2>" in pdf_html
          or "<h2>COURT & CASE HEADER</h2>" in pdf_html)
    check("not escaped into visible tags", "&lt;h2&gt;" not in pdf_html)
    check("not wrapped in a <pre> block", "<pre>" not in pdf_html)
    check("and it carries styles for the real elements", ".draft-body h2" in pdf_html)

    print("\n[9] Every write boundary normalises")
    art = artifacts.create_artifact(TITLE, MARKDOWN, "bail_regular", None, None, {}, {})
    created.append(art["artifact_uid"])
    check("create_artifact stores HTML, never raw markdown", C.is_html(art["content"]))
    check("and no literal ** reached the column", "**" not in art["content"])

    updated = artifacts.update_artifact(art["artifact_uid"], content="## LATER EDIT\n\nSome **bold** text.")
    check("update_artifact normalises too", C.is_html(updated["content"]))
    check("no ** in the updated column", "**" not in updated["content"])

    passthrough = artifacts.update_artifact(art["artifact_uid"], content="<p>Editor <strong>HTML</strong>.</p>")
    check("editor HTML passes through untouched",
          passthrough["content"] == "<p>Editor <strong>HTML</strong>.</p>")

    print("\n[10] Refine reads the projection, not the markup")
    blocks = refine.split_blocks(html)
    check("HTML splits into real blocks -- it was 1 for every draft",
          len(blocks) > 3, f"{len(blocks)} blocks")
    check("blocks carry their section",
          any(b.section == "COURT & CASE HEADER" for b in blocks),
          str([b.section for b in blocks[:3]]))
    changes = refine.diff_blocks(html, html.replace("34 years", "35 years"))
    check("a one-word edit is one changed block", len(changes) == 1, f"{len(changes)} changes")

    print("\n[11] The migration: idempotent, non-destructive, dry by default")
    import importlib.util
    _spec = importlib.util.spec_from_file_location(
        "_migrate", _BACKEND_DIR / "scripts" / "migrate_artifact_content_html.py"
    )
    mig = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(mig)  # type: ignore[union-attr]

    check("a clean HTML row is left alone", mig.repaired(html)[1] == "")
    check("a markdown row is converted", mig.repaired(MARKDOWN)[1] == "markdown")

    # The three leak shapes seen on the live database, in one document.
    LEAKED = ("<p>**SESSIONS COURT, PUNE** <br>**BAIL APPLICATION NO. 12**</p>"
              "<p>---</p><p>&lt;h3&gt;1. FACTS&lt;/h3&gt;</p>"
              "<p>## 2. GROUNDS</p><p>The applicant is innocent.</p>")
    fixed, reason = mig.repaired(LEAKED)
    check("leaked markdown inside HTML is detected", reason.startswith("html+"), reason)
    check("every leak kind is named",
          {"bold", "rule", "escaped-tags", "heading"} <= set(reason.split("+")[1:]), reason)
    check("bold becomes real emphasis, not asterisks",
          "<strong>SESSIONS COURT, PUNE</strong>" in fixed and "**" not in fixed)
    check("an escaped tag becomes a real heading",
          "<h3>1. FACTS</h3>" in fixed and "&lt;h3&gt;" not in fixed, fixed[:120])
    check("a markdown heading becomes a heading", "<h2>2. GROUNDS</h2>" in fixed, fixed[-140:])
    # `---` after a paragraph line is a setext H2 in CommonMark: re-rendering
    # naively promotes the line ABOVE each separator into a heading.
    check("a rule stays a rule and does not promote the line above it",
          "<hr" in fixed and "<h2>BAIL APPLICATION NO. 12</h2>" not in fixed, fixed[:200])
    check("the hard break survives the text projection",
          "<br" in fixed, fixed[:120])
    check("the prose survives", "The applicant is innocent." in C.to_plain_text(fixed))
    check("no word is lost", not mig.lost_words(LEAKED, fixed),
          str(mig.lost_words(LEAKED, fixed)[:6]))
    check("running it again changes nothing -- resumable", mig.repaired(fixed)[1] == "")
    check("empty content is not 'repaired' into markup", mig.repaired("")[1] == "")

    # The guard on the irreversible step: prose that disappears blocks the row.
    check("dropping a word is detected", mig.lost_words("<p>alpha beta</p>", "<p>alpha</p>") == ["beta"])
    check("a list marker becoming an <ol> is NOT counted as loss",
          not mig.lost_words("<p>1. First ground</p>", "<ol><li>First ground</li></ol>"))
    src = (_BACKEND_DIR / "scripts" / "migrate_artifact_content_html.py").read_text(encoding="utf-8")
    check("writing needs an explicit --apply", '"--apply", action="store_true"' in src)
    check("and the previous values are backed up before the first UPDATE",
          src.index("backup.open") < src.index("UPDATE workspace_artifacts"))

    # ---------------------------------------------------------------------
    # Presentation survives a save, and only presentation
    # ---------------------------------------------------------------------
    #
    # `style` was stripped from everything, which was right while nothing could
    # set one. The editor now has a font picker, a size picker, alignment,
    # spacing and indent — so the old rule meant a lawyer could change the font,
    # watch it change, and lose it on the next autosave. Formatting discarded in
    # silence is the worst shape a bug can take, and these are the checks that
    # say it is fixed and stays fixed.
    print("\n[12] Word-level formatting survives a save")
    for label, html, want in [
        ("alignment", '<p style="text-align: justify">x</p>', "text-align: justify"),
        ("font family", '<p><span style="font-family: Arial">x</span></p>', "font-family: Arial"),
        ("font size", '<p><span style="font-size: 14pt">x</span></p>', "font-size: 14pt"),
        ("colour", '<p><span style="color: #1a3d8f">x</span></p>', "color: #1a3d8f"),
        ("highlight", '<p><mark style="background-color: #fff3a3">x</mark></p>', "background-color"),
        ("line spacing", '<p style="line-height: 2">x</p>', "line-height: 2"),
        ("indent", '<p style="margin-left: 0.5in">x</p>', "margin-left: 0.5in"),
        # The browser rewrites `page-break-after: always` to this on the way
        # out, so this is the spelling that actually arrives on save.
        ("a page break", '<hr data-page-break="true" style="break-after: page">', "break-after: page"),
    ]:
        check(f"{label} survives", want in C.ensure_html(html), C.ensure_html(html))

    print("\n[13] …and nothing that can reach outside the document does")
    # The reason `style` was banned in the first place is in the module
    # docstring: the PDF renderer will fetch whatever URL it is handed.
    for label, html, forbidden in [
        ("a background image", '<p style="background-image: url(http://evil/x.png)">x</p>', "url("),
        ("a url inside a font", '<p><span style="font-family: url(http://e/f)">x</span></p>', "url("),
        ("an IE expression", '<p style="width: expression(alert(1))">x</p>', "expression"),
        ("a comment splice", '<p style="color: red/*x*/">x</p>', "/*"),
        ("position: fixed", '<p style="position: fixed">x</p>', "position"),
        ("behaviour binding", '<p style="behavior: url(#x)">x</p>', "behavior"),
    ]:
        check(f"{label} is refused", forbidden.lower() not in C.ensure_html(html).lower(),
              C.ensure_html(html))
    mixed = '<p style="text-align: center; background-image: url(http://e/x); font-size: 13pt">x</p>'
    check("a style is cleaned declaration by declaration, not dropped whole",
          "text-align: center" in C.ensure_html(mixed)
          and "font-size: 13pt" in C.ensure_html(mixed)
          and "url(" not in C.ensure_html(mixed), C.ensure_html(mixed))
    check("an unknown marker attribute is still refused",
          "data-anything" not in C.ensure_html('<hr data-anything="1">'))
    check("saving formatted content twice changes nothing — autosave depends on it",
          C.ensure_html(C.ensure_html(mixed)) == C.ensure_html(mixed))
    # Formatting is not words: a font change must not invalidate an AI review,
    # which is keyed on `content_version`, nor alter any model-facing projection.
    styled = '<p style="text-align: justify"><span style="font-size: 14pt">It is submitted.</span></p>'
    plain = "<p>It is submitted.</p>"
    check("formatting does not change the plain-text projection",
          C.to_plain_text(C.ensure_html(styled)) == C.to_plain_text(plain))
    check("…nor the content version a review is keyed on",
          C.content_version(C.ensure_html(styled)) == C.content_version(plain))
finally:
    removed = cleanup()
    print(f"\n  cleaned up {removed} draft(s)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
