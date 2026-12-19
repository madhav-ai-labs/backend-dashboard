from __future__ import annotations

import re

# Ordered most-specific first. Each entry is a document type and the patterns
# that identify it.
#
# Patterns are matched on WORD BOUNDARIES. The previous implementation used bare
# substring tests, and `"fir" in value` matches "first", "firm", "confirm" and
# "affirmed" -- words that appear in nearly every judgment -- so almost any
# upload was filed as an FIR regardless of what it actually was.
#
# There are two lists, and the reason is in `classify_document`'s docstring: a
# filename states what a paper IS, while a body MENTIONS every type in passing.
# One shared list has to be loose enough for names and is then wrong on bodies.
#
# ⚠️ **This classification decides whether a court order is ever recorded.**
# `casespace/hearings.py::order_from_document` returns immediately unless the
# type is `court_order` or `judgment`, so a misfiled order silently produces no
# record at all -- the matter's Court orders section simply stays empty. That is
# what made the old order wrong rather than merely untidy: `affidavit` and
# `petition` were both tested *before* `court_order`, and `petition` matched a
# bare `\bapplication\b`, which appears in the first page of most orders ("this
# application is allowed"). Measured on this database 19 Dec 2026: a filed
# Special Leave Petition was classified `affidavit`.

#: Patterns for the FILE NAME. People name a paper for what it is.
_NAME_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("fir", (r"first information report", r"\bf\.?i\.?r\.?\b")),
    ("charge_sheet", (r"\bcharge[\s-]?sheet\b", r"\bchargesheet\b")),
    # A file called a judgment or a decree is one, whatever else it mentions.
    # Ahead of `affidavit` and `petition`; bare "order" is weaker and waits
    # below, because "Petition against order dated X.pdf" is a petition.
    ("court_order", (r"\bjudgment\b", r"\bjudgement\b", r"\bdecree\b")),
    ("affidavit", (r"\baffidavit\b",)),
    ("contract", (r"\bagreement\b", r"\bcontract\b", r"\bmemorandum of understanding\b")),
    # `\bapplication\b` was here and is deliberately gone -- see the note above.
    # An SLP is a petition, and is almost always named "SLP".
    ("petition", (r"\bpetition\b", r"\bwrit\b", r"\bspecial\s+leave\b", r"\bs\.?l\.?p\.?\b")),
    ("court_order", (r"\border\b",)),
    ("notice", (r"\bnotice\b",)),
]

#: Patterns for the BODY, anchored to the paper's own heading. An Indian
#: judgment heads its operative part "ORDER" or "J U D G M E N T", often with
#: the letters spaced out, so the anchors tolerate spacing. Nothing here matches
#: a type merely mentioned mid-sentence, which is the whole point.
_SPACED = {letter: letter + r"\s*" for letter in "abcdefghijklmnopqrstuvwxyz"}


def _heading(word: str) -> str:
    """A pattern for a line that is *just* `word`, tolerating letters spaced out
    ("J U D G M E N T") and trailing punctuation.

    ⚠️ A line that merely *starts* with the word is not a heading. "Order dated
    14-03-1978 passed by the High Court" is a petition quoting the order it
    challenges, and matching it here is how a petition becomes a court order and
    invents a record nobody filed.
    """
    return r"(?m)^\W{0,4}" + "".join(_SPACED[c] for c in word)[:-3] + r"\W{0,6}$"


def _spelt_out(word: str) -> str:
    r"""A pattern for `word` with its letters spaced apart — "J U D G M E N T".

    Matched **anywhere**, not only as a heading, and that is safe for a reason
    the heading anchors are not: ordinary prose never spaces a word's letters
    out, so there is nothing for this to collide with. It is the counterpart of
    `_heading` for text that reached us as one line.

    ⚠️ Needed because a heading anchor is only as good as the line breaks.
    Measured 19 Dec 2026: real extracted PDFs here keep 92–137 newlines, so the
    anchors do hold in production — but a `.txt` upload has none, and the test
    fixtures' own `pdf()` helper produces one flat line. Relying on `^...$`
    alone made a spaced judgment heading unreadable in exactly those cases.
    """
    return r"\s+".join(word)


_TEXT_RULES: list[tuple[str, tuple[str, ...]]] = [
    ("fir", (r"first information report", r"\bf\.?i\.?r\.?\s*n[oO]\b")),
    ("charge_sheet", (r"\bcharge[\s-]?sheet\b", r"\bchargesheet\b")),
    ("court_order", (_heading("judgment"), _heading("judgement"), _heading("order"),
                     _spelt_out("judgment"), _spelt_out("judgement"), _spelt_out("order"),
                     r"\border\s+sheet\b", r"\bdecree\b")),
    # The phrases below are taken from real filings on this database, not
    # guessed: a matrimonial petition opens "An application under section 9 of
    # the Hindu Marriage act, 1955", and an SLP's cover reads "PETITION FOR
    # SPECIAL LEAVE TO APPEAL (CRL)". `\bapplication\b` on its own stays out --
    # qualified by "under section" it names the paper, bare it names a request
    # inside someone else's order.
    ("petition", (_heading("petition"), r"\bspecial\s+leave\s+petition\b", r"\bwrit\s+petition\b",
                  r"\bpetition\s+for\s+special\s+leave\b",
                  r"\b(?:petition|application)\s+under\s+(?:section|article|s\.)\b",
                  r"\bunder\s+articles?\s+(?:32|136|226|227)\b")),
    ("affidavit", (_heading("affidavit"), r"\bi,?\s+the\s+deponent\b", r"\bverified\s+at\b")),
    ("contract", (r"\bthis\s+agreement\s+is\s+made\b", r"\bmemorandum of understanding\b")),
    ("notice", (_heading("notice"), r"\blegal\s+notice\b")),
]


def _match(value: str, rules: list[tuple[str, tuple[str, ...]]]) -> str | None:
    for doc_type, patterns in rules:
        if any(re.search(p, value) for p in patterns):
            return doc_type
    return None


def classify_document(filename: str, text: str) -> str:
    """
    Best-effort document type.

    The filename is consulted on its own first: people name legal documents for
    what they are ("Order dated 14-03-1978.pdf"), whereas the body of a judgment
    mentions every document type in passing, so body text alone misclassifies.

    A lawyer's own answer always wins over this one -- `documents/service.py`
    only calls this when the type was not set by hand -- so being wrong here is
    recoverable, and being wrong in a way nobody can see is not. That is why the
    body patterns are anchored to a paper's own heading rather than matching a
    type word anywhere in the first two pages.
    """
    by_name = _match((filename or "").lower(), _NAME_RULES)
    if by_name:
        return by_name
    return _match((text or "")[:2000].lower(), _TEXT_RULES) or "document"


#: The types that make a paper an order of the matter.
ORDER_TYPES = ("court_order", "judgment")


def reads_as_order(text: str) -> bool:
    """True when a paper's own opening says it is an order or a judgment.

    `casespace/hearings.py::order_from_document` asks this beside the stored
    `document_type`, so a correctly-written order is still recorded when it was
    filed under the wrong type -- the stored type is this module's guess, or a
    guess made before these rules were fixed, while the heading is the paper's
    own word for itself.

    Deliberately the *same* rules and the same precedence as the body half of
    `classify_document`, rather than a second opinion written beside it: one
    wrong answer is recoverable, two answers that disagree about the same paper
    are a defect nobody can reason about.
    """
    return _match((text or "")[:2000].lower(), _TEXT_RULES) in ORDER_TYPES
