"""
Canonical document content: HTML in the database, projections everywhere else.

### The invariant

`workspace_artifacts.content` is **always HTML**. Everything else is derived
from it:

    canonical HTML -> plain text   (analysis, statutory, refine)
    canonical HTML -> sections     (structural checks)
    canonical HTML -> DOCX / PDF / Markdown   (exports, at export time)

There is no second authoritative format and no consumer that sniffs which one it
got. That is the whole point of this module.

### Why it exists

The drafting model emits markdown -- `**bold**`, `---`, `### heading`. The
frontend converted only `#` headings, so everything else arrived in a WYSIWYG
editor as literal characters: a pleading headed `**SESSIONS COURT, VARANASI**`.
The editor then autosaved `getHTML()` back, so the column ended up holding
markdown at generation and HTML after the first keystroke -- 11 HTML rows and 8
markdown rows on the live database, 8 of them with literal `**` inside.

Every server-side reader of `content` was written for one format and given the
other. The visible symptom was the Insights panel reporting "Section not found:
Court & Case Header" against a draft that plainly had one. The quiet ones were
`export_markdown` writing HTML into a `.md` file, and `export_docx` splitting on
`\\n` -- which TipTap HTML does not contain -- so a DOCX export was one paragraph
holding the entire pleading.

The fix is at the boundary: convert once, on the way in.
"""

from __future__ import annotations

import hashlib
import re
from typing import Any, Iterable

from lxml import html as lxml_html
from markdown_it import MarkdownIt

# `commonmark` plus tables. Deliberately not the full "gfm-like" preset:
# strikethrough and autolinking add nothing to a pleading and give the model
# more syntax to leak.
_MD = MarkdownIt("commonmark").enable("table")

# Tags the editor (TipTap StarterKit) and our own conversion can produce. Used
# to tell "this is already our HTML" from "this is prose that happens to contain
# a < character".
_KNOWN_TAGS = (
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote",
    "strong", "em", "br", "hr", "table", "thead", "tbody", "tr", "th", "td",
    "a", "code", "pre", "s", "u",
)
_HTML_HINT = re.compile(
    r"<\s*(?:" + "|".join(_KNOWN_TAGS) + r")(?:\s[^>]*)?>", re.IGNORECASE
)

_BLOCK_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "blockquote", "tr", "div", "hr", "pre",
}
_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")


# ---------------------------------------------------------------------------
# Into canonical form
# ---------------------------------------------------------------------------

def is_html(text: str | None) -> bool:
    """Whether this already looks like our canonical HTML.

    Checked against the tags we actually produce rather than any `<`, so a
    draft that merely mentions "under s. 5 <of the Act>" is not mistaken for
    markup.
    """
    return bool(text) and bool(_HTML_HINT.search(text or ""))


def markdown_to_html(markdown: str | None) -> str:
    """Render markdown to the HTML the editor understands.

    This is the conversion that closes the leak. Everything the drafting prompt
    can legitimately emit -- headings, numbered and bulleted lists, bold and
    italic, blockquotes, tables, horizontal rules -- becomes real markup instead
    of arriving as punctuation in the lawyer's document.
    """
    if not markdown or not markdown.strip():
        return ""
    return _MD.render(markdown).strip()


def ensure_html(text: str | None) -> str:
    """The single normaliser. Idempotent: HTML in, the same HTML out.

    Called at every write boundary -- generation, refine, and the artifact
    PATCH -- so there is no path by which markdown can reach the column again.
    """
    if not text or not text.strip():
        return ""
    if is_html(text):
        return text.strip()
    return markdown_to_html(text)


def _parse(html: str) -> Any:
    """Parse a fragment, tolerating the malformed.

    `fragment_fromstring` with a wrapper rather than `fromstring`: the latter
    unwraps a single-element document, so a draft that happens to be one
    paragraph would come back as that paragraph instead of a container.
    """
    if not html or not html.strip():
        return lxml_html.fragment_fromstring("<div></div>")
    try:
        return lxml_html.fragment_fromstring(html, create_parent="div")
    except Exception:
        # Genuinely unparseable: treat it as text so callers still get
        # something sane rather than an exception from a getter.
        safe = (html or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        return lxml_html.fragment_fromstring(f"<div>{safe}</div>")


# ---------------------------------------------------------------------------
# Projections
# ---------------------------------------------------------------------------

def to_plain_text(html: str | None) -> str:
    """A faithful plain-text projection of the document.

    Block-aware on purpose. `lxml`'s own `text_content()` concatenates without
    separators, so `</p><p>` becomes a word boundary that never existed and
    "…in custody" + "2. The applicant…" reads as one sentence. Every downstream
    check -- paragraph diffing, statutory extraction, section structure --
    depends on the paragraph breaks surviving.
    """
    if not html:
        return ""
    if not is_html(html):
        return html.strip()  # already text (or markdown); nothing to unwrap

    root = _parse(html)
    out: list[str] = []

    def walk(node: Any) -> None:
        tag = str(getattr(node, "tag", "")).lower()
        if tag == "br":
            out.append("\n")
        if node.text:
            out.append(node.text)
        for child in node:
            walk(child)
            if child.tail:
                out.append(child.tail)
        if tag in _BLOCK_TAGS:
            out.append("\n\n")

    walk(root)
    text = "".join(out)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return "\n".join(line.strip() for line in text.splitlines()).strip()


def sections(html: str | None) -> list[dict[str, Any]]:
    """The document's real structure, from its real headings.

    This is what replaces searching the body for a template's section *label*.
    A draft headed "IN THE SESSIONS COURT AT PUNE" has a court header; it simply
    does not contain the words "Court & Case Header", and the old check reported
    that as a missing section on almost every document.

    A document with no headings yields one untitled section holding everything,
    so callers never have to special-case it.
    """
    if not html:
        return []
    root = _parse(html if is_html(html) else markdown_to_html(html))

    found: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    # Top-level children only, NOT `root.iter()`. The parse wrapper is itself a
    # `div`, so iterating everything made the wrapper its own untitled section
    # containing the entire document — and nested blocks (`blockquote > p`)
    # counted their text twice.
    for node in root:
        tag = str(getattr(node, "tag", "")).lower()
        if tag in _HEADING_TAGS:
            current = {
                "level": int(tag[1]),
                "heading": _clean(node.text_content()),
                "text": "",
            }
            found.append(current)
            continue
        body = _clean(node.text_content())
        if not body:
            continue
        if current is None:
            # Text before any heading still belongs somewhere, so callers never
            # have to special-case a document that opens without one.
            current = {"level": 0, "heading": "", "text": ""}
            found.append(current)
        current["text"] = f"{current['text']} {body}".strip()
    return found


def _clean(text: str | None) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def content_version(html: str | None) -> str:
    """A stable id for the *text* of a document.

    Keys an AI review to what it actually reviewed. Hashed from the plain-text
    projection rather than the markup, so re-saving the same document with
    different attribute order or whitespace does not invalidate a review that is
    still perfectly valid — while a real edit does.
    """
    return hashlib.sha256(to_plain_text(html).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Out of canonical form (exports only)
# ---------------------------------------------------------------------------

# Square brackets are deliberately NOT escaped. In a pleading `[CASE_NO]` is a
# placeholder the lawyer must fill, not a link, and the drafting prompt's rule 9
# puts one at every unsupplied value — escaping them would export a document
# full of `\[CASE_NO\]`.
_MD_ESCAPE = re.compile(r"([\\`*_])")


def html_to_markdown(html: str | None) -> str:
    """Canonical HTML -> Markdown, for the Markdown export only.

    Hand-written rather than a new dependency: the input is not arbitrary web
    HTML, it is TipTap StarterKit output over a small, known tag set. Markdown
    is an export format here, never storage — converting on save would mean a
    lossy round trip through every autosave.
    """
    if not html:
        return ""
    if not is_html(html):
        return html.strip()

    root = _parse(html)
    lines: list[str] = []

    def inline(node: Any) -> str:
        tag = str(getattr(node, "tag", "")).lower()
        inner = "".join(
            [_MD_ESCAPE.sub(r"\\\1", node.text or "")]
            + [inline(c) + _MD_ESCAPE.sub(r"\\\1", c.tail or "") for c in node]
        )
        if tag in ("strong", "b"):
            return f"**{inner}**"
        if tag in ("em", "i"):
            return f"*{inner}*"
        if tag == "code":
            return f"`{inner}`"
        if tag == "a":
            return f"[{inner}]({node.get('href', '')})"
        if tag == "br":
            return "  \n"
        return inner

    def block(node: Any, depth: int = 0, ordinal: int | None = None) -> None:
        tag = str(getattr(node, "tag", "")).lower()
        if tag in _HEADING_TAGS:
            lines.append("#" * int(tag[1]) + " " + inline(node).strip())
            lines.append("")
        elif tag == "p":
            body = inline(node).strip()
            if body:
                lines.append(body)
                lines.append("")
        elif tag == "blockquote":
            for child in node:
                block(child, depth)
            # Prefix the block just emitted.
            while lines and lines[-1] == "":
                lines.pop()
            quoted = [f"> {ln}" if ln else ">" for ln in lines[-1:]]
            if quoted:
                lines[-1:] = quoted
            lines.append("")
        elif tag in ("ul", "ol"):
            index = 1
            for child in node:
                if str(child.tag).lower() != "li":
                    continue
                marker = f"{index}." if tag == "ol" else "-"
                lines.append("  " * depth + f"{marker} {inline(child).strip()}")
                for nested in child:
                    if str(nested.tag).lower() in ("ul", "ol"):
                        block(nested, depth + 1)
                index += 1
            lines.append("")
        elif tag == "hr":
            lines.append("---")
            lines.append("")
        else:
            for child in node:
                block(child, depth)

    for child in root:
        block(child)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip() + "\n"


def iter_blocks(html: str | None) -> Iterable[dict[str, Any]]:
    """Flat block stream for renderers: `{kind, level, text, runs}`.

    Shared by the DOCX exporter so the walk lives in one place. `runs` carries
    the bold/italic spans, which is what turns a flat paragraph dump into a
    document that keeps its emphasis.
    """
    if not html:
        return []
    root = _parse(html if is_html(html) else markdown_to_html(html))
    blocks: list[dict[str, Any]] = []

    def runs_of(node: Any, bold: bool = False, italic: bool = False) -> list[dict[str, Any]]:
        runs: list[dict[str, Any]] = []
        if node.text:
            runs.append({"text": node.text, "bold": bold, "italic": italic})
        for child in node:
            tag = str(getattr(child, "tag", "")).lower()
            runs.extend(
                runs_of(
                    child,
                    bold or tag in ("strong", "b"),
                    italic or tag in ("em", "i"),
                )
            )
            if child.tail:
                runs.append({"text": child.tail, "bold": bold, "italic": italic})
        return [r for r in runs if r["text"]]

    def walk(node: Any, list_kind: str | None = None, index: int = 0) -> None:
        for child in node:
            tag = str(getattr(child, "tag", "")).lower()
            if tag in _HEADING_TAGS:
                blocks.append({"kind": "heading", "level": int(tag[1]),
                               "text": _clean(child.text_content()), "runs": runs_of(child)})
            elif tag == "p":
                text = _clean(child.text_content())
                if text:
                    blocks.append({"kind": "paragraph", "level": 0,
                                   "text": text, "runs": runs_of(child)})
            elif tag in ("ul", "ol"):
                counter = 0
                for item in child:
                    if str(item.tag).lower() != "li":
                        continue
                    counter += 1
                    blocks.append({
                        "kind": "ordered-item" if tag == "ol" else "bullet-item",
                        "level": 0, "index": counter,
                        "text": _clean(item.text_content()), "runs": runs_of(item),
                    })
            elif tag == "blockquote":
                text = _clean(child.text_content())
                if text:
                    blocks.append({"kind": "quote", "level": 0, "text": text,
                                   "runs": runs_of(child)})
            elif tag == "hr":
                blocks.append({"kind": "rule", "level": 0, "text": "", "runs": []})
            else:
                walk(child, list_kind, index)

    walk(root)
    return blocks
