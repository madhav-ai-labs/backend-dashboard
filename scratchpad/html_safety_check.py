"""A draft is made of a draft's tags, and the PDF renderer loads nothing.

    python Backend/scratchpad/html_safety_check.py

A draft is saved with whatever HTML the client sends and is later handed to a
PDF renderer that fetches any URL in its input and embeds a local file when
asked to (`rel="attachment"`). Unsanitised, that is a way to make the server
read its own files or call its own network.

* `ensure_html` — the one normaliser at every write boundary — keeps the
  editor's tags and removes everything else, without losing text;
* clean HTML comes back byte for byte, so a save is still idempotent;
* a hostile draft saved through the API is stored already reduced;
* the PDF renderer is given a fetcher that refuses every request.

Risk register: FE-001, FE-002, DOC-005, AGENT-012, RAG-017. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from pathlib import Path

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.db import fetch_one
from Backend.drafting import content as C, pdf_export

s = Suite("draft HTML safety")
fx = Fixture()
api = Api()
BACKEND = Path(__file__).resolve().parents[1]

EDITOR = ('<h2>GROUNDS</h2><p>The <strong>applicant</strong> relies on '
          '<a target="_blank" rel="noopener noreferrer nofollow" href="https://indiankanoon.org/doc/1/">this order</a> '
          'and <em>parity</em>.</p><ol start="3"><li><p>First ground.</p></li><li><p>Second &amp; last.</p></li></ol>'
          '<blockquote><p>Quoted &lt;text&gt;.</p></blockquote><hr><p>Under s. 5, a &lt; b.<br>Next line.</p>'
          '<table><tbody><tr><th colspan="2"><p>Head</p></th></tr><tr><td><p>A</p></td><td rowspan="1"><p>B</p></td></tr></tbody></table>'
          '<pre><code class="language-text">verbatim</code></pre>')

HOSTILE = {
    "a script": ('<p>Before<script>fetch("/account/export")</script>After</p>', ["<script", "fetch("]),
    "an event handler": ('<p onclick="steal()" onmouseover="x()">Text</p>', ["onclick", "onmouseover", "steal"]),
    "an image on an internal address": ('<p>See <img src="http://169.254.169.254/latest/meta-data/"> here</p>',
                                         ["<img", "169.254"]),
    "a local file as an image": ('<p><img src="file:///e:/madhav-ai/Backend/.env">x</p>', ["<img", "file:"]),
    "an attachment link to a local file": ('<p><a rel="attachment" href="file:///etc/passwd">env</a></p>',
                                            ["file:", "attachment"]),
    "an attachment <link>": ('<link rel="attachment" href="file:///etc/hosts"><p>Body</p>', ["<link", "file:"]),
    "a stylesheet import": ('<style>@import url("http://10.0.0.1/x.css");</style><p>Body</p>', ["<style", "@import"]),
    "an inline style": ('<p style="background:url(http://10.0.0.1/a.png)">Body</p>', ["style=", "url("]),
    "a javascript: link": ('<p><a href="javascript:alert(1)">click</a></p>', ["javascript:"]),
    "a data: link": ('<p><a href="data:text/html,<script>1</script>">click</a></p>', ["data:", "<script"]),
    "a frame": ('<iframe src="http://localhost:8000/admin"></iframe><p>Body</p>', ["<iframe", "localhost"]),
    "an embedded object": ('<object data="file:///etc/passwd"></object><embed src="x.swf"><p>Body</p>',
                           ["<object", "<embed"]),
    "an SVG with script": ('<svg onload="x()"><script>1</script></svg><p>Body</p>', ["<svg", "onload"]),
    "a form": ('<form action="https://evil.example"><input name="q"><button>Go</button></form><p>Body</p>',
               ["<form", "<input", "evil.example"]),
    "a <base>": ('<base href="https://evil.example/"><p>Body</p>', ["<base"]),
    "a meta refresh": ('<meta http-equiv="refresh" content="0;url=https://evil.example"><p>Body</p>', ["<meta"]),
    "a comment": ("<p>Body<!-- <img src=x> --></p>", ["<!--"]),
}

try:
    s.section("the editor's own output is untouched")
    s.check("clean HTML comes back byte for byte", C.ensure_html(EDITOR) == EDITOR)
    s.check("…so normalising twice is normalising once", C.ensure_html(C.ensure_html(EDITOR)) == EDITOR)
    s.check("generated markdown still becomes markup", C.ensure_html("## Grounds\n\n**Bold** and a list:\n\n1. One\n2. Two")
            == "<h2>Grounds</h2>\n<p><strong>Bold</strong> and a list:</p>\n<ol>\n<li>One</li>\n<li>Two</li>\n</ol>")

    s.section("everything else is removed, and the words are kept")
    for name, (html, forbidden) in HOSTILE.items():
        out = C.ensure_html(html)
        s.check(f"{name} does not survive", not any(f.lower() in out.lower() for f in forbidden), out[:120])
    out = C.ensure_html('<p>Before<script>x()</script>After <font color="red">kept</font> <u>under</u></p><div>Block</div>')
    s.check("text around a removed tag is kept; text inside code is not",
            "Before" in out and "After" in out and "kept" in out and "x()" not in out and "<u>under</u>" in out, out)
    s.check("an ordinary link keeps its address", 'href="https://example.org/a"' in C.ensure_html(
        '<p onclick="x()"><a href="https://example.org/a" onclick="y()">link</a></p>'))
    s.check("a mail link and an in-page link are ordinary links",
            'href="mailto:a@b.co"' in C.ensure_html('<p id="x"><a href="mailto:a@b.co">m</a></p>')
            and 'href="#top"' in C.ensure_html('<p id="x"><a href="#top">t</a></p>'))
    s.check("raw HTML carried through markdown is reduced too",
            "<img" not in C.ensure_html("Plain **markdown** with <img src=x onerror=alert(1)> inline")
            and "onerror" not in C.ensure_html("Plain **markdown** with <img src=x onerror=alert(1)> inline"))
    for name, (html, _) in HOSTILE.items():
        once = C.ensure_html(html)
        if C.ensure_html(once) != once:
            s.check(f"reduced output is stable ({name})", False, once[:120])
            break
    else:
        s.check("reduced output is stable: reducing it again changes nothing", True)
    s.check("malformed markup does not raise", isinstance(C.ensure_html("<p>unclosed <strong>bold <a href='"), str))

    s.section("a hostile draft is stored already reduced")
    alice = fx.user("Alice")
    firm = fx.firm("Chambers HTML", owner=alice)
    art = fx.artifact(firm, alice, content="<p>Start.</p>")
    A = api.as_user(alice, firm)
    payload = ('<h2>GROUNDS</h2><p>Real text.<img src="file:///e:/madhav-ai/Backend/.env">'
               '<a rel="attachment" href="file:///etc/passwd">x</a><script>steal()</script></p>')
    r = A.patch(f"/artifacts/{art.uid}", json={"content": payload, "metadata": {}})
    stored = fetch_one("SELECT content FROM workspace_artifacts WHERE id = %s", [art.id])["content"]
    s.check("the save is accepted", r.status_code == 200, r.text[:160])
    s.check("what is stored has no image, script, file: address or attachment",
            not any(bad in stored for bad in ("<img", "<script", "file:", "attachment", "steal")), stored)
    s.check("…and still has the words", "<h2>GROUNDS</h2>" in stored and "Real text." in stored, stored)
    r = A.post("/artifacts", json={"title": "Created hostile", "content": payload})
    created = fetch_one("SELECT content FROM workspace_artifacts WHERE artifact_uid::text = %s",
                        [r.json().get("artifact_uid")]) if r.status_code == 200 else None
    s.check("creating a draft goes through the same boundary", created is not None
            and "<img" not in created["content"] and "file:" not in created["content"], r.text[:160])

    s.section("the PDF renderer loads nothing")
    html = pdf_export._build_pdf_html("Title", payload, court="Sessions Court")
    s.check("the page handed to the renderer carries none of it",
            not any(bad in html for bad in ("<img", "<script", "file:", 'rel="attachment"')), html[-400:])
    s.check("the title and party fields are escaped, not injected", "&lt;script&gt;" in pdf_export._build_pdf_html(
        "<script>x</script>", "<p>b</p>", party_name="<img src=x>") and "<img src=x>" not in pdf_export._build_pdf_html(
        "t", "<p>b</p>", party_name="<img src=x>"))
    refused = Suite.raises(pdf_export._no_fetch, "file:///etc/passwd")
    s.check("the fetcher refuses a local file", isinstance(refused, ValueError))
    s.check("…and a web address, and an internal one", isinstance(Suite.raises(pdf_export._no_fetch, "https://example.org/a.png"), ValueError)
            and isinstance(Suite.raises(pdf_export._no_fetch, "http://169.254.169.254/"), ValueError))
    source = (BACKEND / "drafting" / "pdf_export.py").read_text(encoding="utf-8")
    s.check("every render is given that fetcher", source.count("HTML(string=") == 1
            and "HTML(string=html_content, url_fetcher=_no_fetch)" in source)
    s.check("no other module renders HTML to PDF", [
        p.relative_to(BACKEND).as_posix() for p in BACKEND.rglob("*.py")
        if not p.relative_to(BACKEND).as_posix().startswith((".venv/", "scratchpad/"))
        and "weasyprint" in p.read_text(encoding="utf-8", errors="replace").lower()
        and p.name != "pdf_export.py" and "import" in p.read_text(encoding="utf-8", errors="replace")
        and "from weasyprint" in p.read_text(encoding="utf-8", errors="replace")] == [])
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
