"""Small helpers for the CaseSpace suites.

    pdf(["page one text", "", "page three text"]) -> bytes of a real PDF

A real PDF, built with pypdf, whose pages carry a text layer or none at all. A
page given as "" is a blank page: what a scanned page looks like to a text
extractor. Suites upload these through the real route so that page numbers,
"this page has no text" and the reading of a document are tested on what the
parser actually produces, not on a string made to look like its output.

    scripted(lines_for)  -> a stand-in for the model

`lines_for(prompt)` returns the text the "model" answers with. Reading a
document is tested with a scripted model so that what is being tested is the
checking of its answer — a line whose quote is not in the passage must be
dropped whoever wrote it.
"""
from __future__ import annotations

import io
from typing import Callable, Sequence


def _escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def pdf(pages: Sequence[str]) -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    font_ref = writer._add_object(font)
    for text in pages:
        page = writer.add_blank_page(width=595, height=842)
        if not text:
            continue
        lines, words, current = [], text.split(), ""
        for word in words:
            if len(current) + len(word) + 1 > 85:
                lines.append(current)
                current = word
            else:
                current = f"{current} {word}".strip()
        if current:
            lines.append(current)
        body = "BT /F1 10 Tf 40 800 Td 13 TL " + " ".join(f"({_escape(line)}) Tj T*" for line in lines) + " ET"
        stream = DecodedStreamObject()
        stream.set_data(body.encode("latin-1", errors="replace"))
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref})})
        page[NameObject("/Contents")] = writer._add_object(stream)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def scripted(lines_for: Callable[[str], str]) -> tuple[Callable, list[str]]:
    """A replacement for `adapter._stream_ollama`, and the prompts it was sent."""
    prompts: list[str] = []

    def stream(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        prompts.append(user_prompt)
        yield lines_for(user_prompt)

    return stream, prompts
