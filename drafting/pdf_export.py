"""
PDF export for drafted documents.

⚠️ **This module renders; it does not decide the format.** The page size,
margins and typography used to be hardcoded here -- A4, 1in/1.25in, Cambria
12pt -- for every court in India, which format spec §8 forbids outright
("never hard-code one universal 'Indian legal document' format"). They now come
from a `FormatSpec` resolved by `format_spec.py`, and this module reads it.

Passing no spec falls back to `GENERIC_INDIA`, whose values are exactly what was
hardcoded here before, so today's output is unchanged. What changed is that the
values are now inspectable, attributed to a source, and replaceable by a real
court profile without editing this file.

Ported (data/HTML template only, not MVP's routing) from Backend-mvp, which
used WeasyPrint. WeasyPrint has real system-level dependencies (Pango,
Cairo, GDK-PixBuf) that may not be present on every deployment target, so
this module fails soft: if WeasyPrint isn't importable, `export_draft_pdf()`
returns a structured fallback response instead of crashing the request, and
the router surfaces that as a 200 with a "fallback" status rather than a 500.
"""

from __future__ import annotations

import logging
import re
import tempfile
from typing import Any, Optional

from Backend.drafting.content import REVIEW_NOTICE, ensure_html
from Backend.drafting.format_spec import GENERIC_INDIA, FormatSpec

try:
    from weasyprint import HTML  # type: ignore
    WEASYPRINT_AVAILABLE = True
except Exception:
    WEASYPRINT_AVAILABLE = False


def _esc(value: str) -> str:
    """Escape a plain-text VALUE for HTML (title, party names, court)."""
    return (value or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _body(draft_text: str) -> str:
    """The draft, as markup.

    `content` is canonical HTML, so it is injected as-is rather than escaped
    into a `<pre>` -- escaping would print the tags, and `<pre>` would render a
    formatted pleading as monospaced source. Anything that is not our HTML (a
    caller passing raw text) is normalised first, so the branch cannot leak.

    `ensure_html` is also what makes "the document is ours" true: it removes
    every tag and attribute a draft has no use for, so nothing here can ask the
    renderer to load a URL or attach a file (and `_no_fetch` refuses if it does).
    """
    return ensure_html(draft_text or "")


def _no_fetch(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """The renderer loads nothing.

    WeasyPrint will fetch any URL in the markup it is given — an image on an
    internal address, a `file://` path, a link marked as an attachment (which
    it embeds, whole, in the PDF). The template uses no external resource at
    all: fonts are named, not linked, and there are no images. So every fetch
    is refused, whatever asked for it.
    """
    raise ValueError("external resources are not loaded during PDF export")


def _build_pdf_html(title: str, draft_text: str, party_name: str = "", opposite_party: str = "",
                    court: str = "", spec: Optional[FormatSpec] = None) -> str:
    body_html = _body(draft_text)
    safe_title = _esc(title)
    safe_party = _esc(party_name)
    safe_opposite = _esc(opposite_party)
    safe_court = _esc(court)

    fmt = (spec or GENERIC_INDIA).formatting
    page = fmt["page"]
    m = fmt["margins"]
    type_ = fmt["typography"]
    margin_rule = f"{m['top']} {m['right']} {m['bottom']} {m['left']}"
    body_font = type_["body_font"]
    body_size = type_["body_size"]
    line_spacing = type_["line_spacing"]
    alignment = fmt["paragraph"]["alignment"]
    heading_size = type_["heading_size"]
    # A profile may switch page numbering off; the generic one keeps it, and
    # keeps it off the first page, exactly as this file used to hardcode.
    page_number = fmt.get("page_number") or {}
    footer_content = (
        '"Page " counter(page) " of " counter(pages)'
        if page_number.get("position") else '""'
    )
    first_page_rule = (
        '  @page :first { @bottom-center { content: ""; } }\n'
        if page_number.get("skip_first_page") else ""
    )

    return f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<title>{safe_title}</title>
<style>
  @page {{
    size: {page['size']} {page['orientation']};
    margin: {margin_rule};
    @bottom-center {{ content: {footer_content}; font-size: 9pt; color: #666; }}
  }}
{first_page_rule}  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{ font-family: {body_font}; font-size: {body_size}; line-height: {line_spacing}; color: #111; text-align: {alignment}; text-justify: inter-word; }}
  .court-header {{ text-align: center; font-weight: bold; font-size: {heading_size}; text-transform: uppercase; letter-spacing: 1px; margin-bottom: 0.6rem; }}
  .parties-block {{ text-align: center; font-size: 11.5pt; margin: 0.8rem 0; line-height: 1.8; }}
  hr.header-rule {{ border: none; border-top: 1.5px solid #111; margin: 0.8rem 0; }}
  .draft-body {{ font-family: {body_font}; font-size: {body_size}; line-height: {line_spacing}; }}
  .draft-body h1, .draft-body h2, .draft-body h3, .draft-body h4 {{ font-weight: bold; text-transform: uppercase; margin: 1rem 0 0.4rem; }}
  .draft-body h1 {{ font-size: {heading_size}; }}
  .draft-body h2 {{ font-size: 12.5pt; }}
  .draft-body h3, .draft-body h4 {{ font-size: 12pt; }}
  .draft-body p {{ margin: 0 0 0.55rem; }}
  .draft-body ol, .draft-body ul {{ margin: 0 0 0.55rem 1.4rem; }}
  .draft-body li {{ margin-bottom: 0.3rem; }}
  .draft-body blockquote {{ margin: 0 0 0.55rem 1.2rem; font-style: italic; }}
  .draft-body hr {{ border: none; border-top: 1px solid #999; margin: 0.8rem 0; }}
  .footer {{ margin-top: 2rem; border-top: 1px solid #ccc; padding-top: 0.6rem; font-size: 8.5pt; color: #888; text-align: center; }}
</style>
</head>
<body>
  <div class="court-header">{safe_court or "[COURT NAME]"}</div>
  <div class="parties-block">
    <strong>{safe_party or "[PETITIONER / APPLICANT]"}</strong> &nbsp;...Petitioner<br>
    <em>Versus</em><br>
    <strong>{safe_opposite or "[RESPONDENT / OPPOSITE PARTY]"}</strong> &nbsp;...Respondent
  </div>
  <hr class="header-rule">
  <article class="draft-body">{body_html}</article>
  <div class="footer">
    Generated by Madhav.ai &mdash; Legal Intelligence Platform &nbsp;|&nbsp;
    {REVIEW_NOTICE} &nbsp;|&nbsp;
    Fill all [PLACEHOLDERS] before submission.
  </div>
</body>
</html>"""


def export_draft_pdf(*, title: str, draft_text: str, party_name: str = "", opposite_party: str = "",
                     court: str = "", spec: Optional[FormatSpec] = None) -> dict[str, Any]:
    """Render a draft to PDF. Returns either a file-path result or a fallback dict.

    Success: {"status": "ok", "path": <tmp pdf path>, "filename": <suggested filename>}
    Unavailable: {"status": "fallback", "message": ..., "hint": ...}
    """
    if not draft_text or not draft_text.strip():
        return {"status": "error", "message": "Draft text is required."}

    if not WEASYPRINT_AVAILABLE:
        return {
            "status": "fallback",
            "message": "PDF rendering is not available on this server (weasyprint is not installed).",
            "hint": "pip install weasyprint --break-system-packages  (also requires system Pango/Cairo libraries)",
        }

    try:
        html_content = _build_pdf_html(title=title, draft_text=draft_text, party_name=party_name,
                                       opposite_party=opposite_party, court=court, spec=spec)
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            pdf_path = tmp.name
        HTML(string=html_content, url_fetcher=_no_fetch).write_pdf(pdf_path)
        filename = re.sub(r"[^a-zA-Z0-9\s_-]", "", title or "draft").strip().replace(" ", "_") or "draft"
        return {"status": "ok", "path": pdf_path, "filename": f"{filename}.pdf"}
    except Exception as exc:
        # The renderer's own message names fonts and temporary paths on this
        # machine. The caller gets a sentence and a reference; the log gets the rest.
        from Backend.security.errors import report, safe_message

        report(logging.getLogger("madhav.drafting.pdf"), exc, "PDF export")
        return {"status": "error", "message": safe_message(exc, "The PDF could not be generated.")}
