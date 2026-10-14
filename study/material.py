"""What a person supplied to a study question: pasted text, or a file of theirs.

    load(text, document_uid, question) -> passages, as evidence

Study Mode can explain something the person brought with them. That material
is theirs, it is not public, and it is not part of any matter. Three things
follow, and each is enforced somewhere other than here:

* **It is read, never obeyed.** It reaches the prompt inside its own fenced
  block (`llm/prompt_safety.py`, kind `supplied`), under the standing rule.
* **It stays on this deployment.** A question that carries material runs as
  `study.answer_material`, declared `local_only`, so no external model is ever
  offered it (`orchestration/operations/study.py`, `llm/governance.py`).
* **A file is read only through the documents service**, which authorizes the
  reader and hands over text only for a document that has no matter, was
  uploaded as study material, and is the caller's own
  (`documents.service.study_material`). This module names no table.

A passage from the material is evidence like any other, with
`source_class: "user_material"`, so an answer can point to it and a reader can
see that the support for a sentence is something they supplied themselves,
which nobody has authenticated.
"""
from __future__ import annotations

import re
from typing import Any

#: Pasted text is bounded on the request (`study/router.py`); a file's text is bounded here.
MAX_PASSAGES = 8
PASSAGE_CHARS = 1200
_PARAGRAPH = re.compile(r"\n\s*\n+")
_WORD = re.compile(r"[a-z0-9]{3,}")
_STOP = frozenset("the and for that this with from have has had are was were been not but any all its his her their which "
                  "shall may will can into upon under such said where when what who whom also there here than then".split())


class MaterialError(Exception):
    """The material cannot be used, with the reason to show the person."""

    def __init__(self, message: str, *, code: str = "invalid_input") -> None:
        super().__init__(message)
        self.code = code


def _terms(text: str) -> set[str]:
    return {w for w in _WORD.findall((text or "").casefold()) if w not in _STOP}


def _pieces(text: str) -> list[str]:
    """Pasted text as passages: its own paragraphs, long ones cut at a sentence."""
    out: list[str] = []
    for paragraph in _PARAGRAPH.split(str(text or "").replace("\r\n", "\n")):
        paragraph = " ".join(paragraph.split())
        while len(paragraph) > PASSAGE_CHARS:
            cut = paragraph.rfind(". ", 0, PASSAGE_CHARS)
            cut = cut + 1 if cut > PASSAGE_CHARS // 2 else PASSAGE_CHARS
            out.append(paragraph[:cut].strip())
            paragraph = paragraph[cut:].strip()
        if paragraph:
            out.append(paragraph)
    return out


def _choose(passages: list[dict[str, Any]], question: str) -> list[dict[str, Any]]:
    """The passages that bear on the question, in the order they appear.

    Short material is used whole. Long material is narrowed to the passages
    sharing the question's words, always keeping the opening, which is where a
    document says what it is.
    """
    if len(passages) <= MAX_PASSAGES:
        return passages
    wanted = _terms(question)
    scored = sorted(range(len(passages)), key=lambda i: (-len(wanted & _terms(passages[i]["text"])), i))
    top = scored[:MAX_PASSAGES]
    if 0 not in top:
        top = top[:MAX_PASSAGES - 1] + [0]
    return [passages[i] for i in sorted(top)]


def load(text: str | None, document_uid: str | None, question: str) -> dict[str, Any]:
    """The supplied material as evidence passages (unlabelled; the caller numbers them).

    Returns `passages`, and `about`: what the material is, in words, with how
    much of it was used. Raises `MaterialError` when there is nothing to read.
    """
    passages: list[dict[str, Any]] = []
    about: list[str] = []
    total = 0
    if document_uid:
        from Backend.documents.service import study_material

        found = study_material(str(document_uid))
        if found is None:
            raise MaterialError("That file is not available as study material. Attach it again.", code="not_found")
        if not found["passages"]:
            raise MaterialError(found.get("reason") or "No text could be read from that file, so there is nothing to explain.")
        for chunk in found["passages"]:
            passages.append({"text": " ".join(str(chunk["text"]).split())[:PASSAGE_CHARS * 2],
                             "page_number": chunk.get("page_number"), "document_uid": found["document_uid"],
                             "document_title": found["title"], "case_title": found["title"],
                             "source_class": "user_material"})
        total += len(found["passages"])
        about.append(f"the file “{found['title']}”" + ("" if found.get("complete", True) else " (only part of it could be read)"))
    if (text or "").strip():
        pieces = _pieces(text)
        if not pieces:
            raise MaterialError("The pasted text is empty.")
        passages += [{"text": piece, "case_title": "Text you pasted", "document_title": "Text you pasted",
                      "source_class": "user_material"} for piece in pieces]
        total += len(pieces)
        about.append("the text you pasted")
    if not passages:
        raise MaterialError("No material was supplied.")
    chosen = _choose(passages, question)
    return {"passages": chosen, "used": len(chosen), "of": total, "about": " and ".join(about),
            "narrowed": len(chosen) < total}
