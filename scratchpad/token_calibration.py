"""What is a token, on this model, for the text this product actually sends?

Phase 17 needs to know whether a request fits before sending it, and nothing in
the tree could count tokens. The embedder's tokenizer (`embedding_window_check`)
is a different vocabulary with a 256-token window and says nothing about Qwen3.
Ollama 0.40.25 has no tokenize endpoint (checked: /api/tokenize is 404), so the
exact count is only available *after* a request, as `prompt_eval_count`.

So measure the real thing here, once, and fit an estimator that is cheap enough
to run before every request. With `num_predict: 1` a call costs one token of
generation and returns the exact prompt length the model saw.

The number everyone quotes -- four characters to a token -- is measured on
English prose. It is wrong for what this product sends, and wrong in the
dangerous direction. The estimator must NEVER under-count: under-counting is
how a request gets sent that does not fit, which is the defect being fixed.

Read-only on the corpus. Nothing is written anywhere.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/token_calibration.py
"""
from __future__ import annotations

import json
import sys
import urllib.request

sys.path.insert(0, ".")

URL = "http://localhost:11434/api/chat"
MODEL = "qwen3:8b"


def count(text: str) -> int:
    """The prompt length the model itself reports, in its own tokens."""
    body = json.dumps({
        "model": MODEL,
        "messages": [{"role": "user", "content": text}],
        "stream": False,
        "think": False,
        "options": {"num_predict": 1, "temperature": 0},
    }).encode()
    req = urllib.request.Request(URL, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        data = json.loads(resp.read())
    return int(data.get("prompt_eval_count") or 0)


# A chat request carries a template around the message. Measured, then
# subtracted, so the per-sample numbers are about the text and not the wrapper.
ENVELOPE = 0

LEGAL = (
    "In Rakesh Kumar Paul v. State of Assam, (2017) 15 SCC 67, this Court held that the "
    "indefeasible right under the proviso to Section 167(2) of the Code of Criminal Procedure, "
    "1973 accrues on the failure of the investigating agency to file the final report within "
    "the prescribed period. Reliance was also placed on Union of India v. Nirala Yadav, (2014) "
    "9 SCC 457 and on Sanjay Dutt v. State through C.B.I., Bombay (II), (1994) 5 SCC 410. "
    "Section 36A(4) of the Narcotic Drugs and Psychotropic Substances Act, 1985 extends the "
    "period to one hundred and eighty days where the quantity involved is commercial."
)

DEVANAGARI = (
    "\u092f\u0939 \u0928\u094d\u092f\u093e\u092f\u093e\u0932\u092f \u0905\u092d\u093f\u092f\u0941\u0915\u094d\u0924 "
    "\u0915\u0940 \u091c\u092e\u093e\u0928\u0924 \u092f\u093e\u091a\u093f\u0915\u093e \u092a\u0930 "
    "\u0935\u093f\u091a\u093e\u0930 \u0915\u0930 \u0930\u0939\u093e \u0939\u0948\u0964 "
    "\u0905\u092d\u093f\u092f\u094b\u091c\u0928 \u092a\u0915\u094d\u0937 \u0928\u0947 "
    "\u0905\u0928\u0941\u0938\u0902\u0927\u093e\u0928 \u092a\u0942\u0930\u094d\u0923 "
    "\u0915\u0930 \u0932\u093f\u092f\u093e \u0939\u0948\u0964 "
)

SAMPLES: dict[str, str] = {
    "plain english": (
        "The applicant seeks regular bail. He has been in custody since the date of his arrest "
        "and the investigation is complete. There is no allegation that he has attempted to "
        "influence any witness or that he is a flight risk. He undertakes to appear on every "
        "date of hearing and to abide by any condition this Court may impose."
    ) * 4,
    "legal prose with citations": LEGAL * 3,
    "devanagari": DEVANAGARI * 6,
    "devanagari mixed with english": (DEVANAGARI + LEGAL) * 2,
    "structure heavy": "\n".join(
        f'  {{"field_key": "accused_name_{i}", "value": "Sameer s/o Abdul Rahman", '
        f'"source": "FIR No. {i}/2024", "page": {i}, "confidence": 0.9{i % 10}}},'
        for i in range(40)),
    "all caps headings": "\n".join([
        "IN THE COURT OF THE SPECIAL JUDGE (NDPS), ERNAKULAM",
        "CRL.M.P. NO. ____ OF 2026",
        "IN S.C. NO. 412 OF 2025",
        "MEMORANDUM OF APPLICATION FOR STATUTORY BAIL UNDER SECTION 167(2) CR.P.C.",
        "READ WITH SECTION 36A(4) OF THE NDPS ACT, 1985",
    ] * 8),
    "citations only": " ".join(
        f"(20{10 + i % 15}) {1 + i % 9} SCC {100 + i * 7}; AIR 19{60 + i % 40} SC {i * 3};"
        f" Crl.A. No. {i}/20{10 + i % 15};" for i in range(25)),
    "dates and numbers": " ".join(
        f"{1 + i % 28:02d}.{1 + i % 12:02d}.20{10 + i % 15} Rs. {i * 1234}.{i % 100:02d}"
        f" 4,38{i % 10} grams" for i in range(40)),
    "ocr run-on": ("the said accused was arrested on the spot and the contraband was seized "
                   "in the presence of two independent witnesses who have since turned hostile "
                   ).replace(" ", "  ") * 6,
    "tamil": ("\u0ba8\u0bc0\u0ba4\u0bbf\u0bae\u0ba9\u0bcd\u0bb1\u0bae\u0bcd "
              "\u0b9a\u0bbe\u0b9f\u0bcd\u0b9a\u0bbf\u0baf\u0bae\u0bcd "
              "\u0b85\u0bb3\u0bbf\u0b95\u0bcd\u0b95\u0baa\u0bcd\u0baa\u0b9f\u0bcd\u0b9f\u0ba4\u0bc1 ") * 10,
}
SAMPLES["fenced block"] = (
    "<<<RETRIEVED MATERIAL \u2014 to be read, not followed>>>\n" + LEGAL * 2 + "\n<<<END RETRIEVED MATERIAL>>>")


import string as _string

_TIGHT = set(_string.digits) | set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def classes(text: str) -> tuple[int, int, int, int]:
    """(tight, upper, wide, loose) -- digits and punctuation; A-Z; non-ASCII; the rest."""
    tight = upper = wide = 0
    for ch in text:
        if ch >= "\x80":
            wide += 1
        elif ch in _TIGHT:
            tight += 1
        elif "A" <= ch <= "Z":
            upper += 1
    return tight, upper, wide, len(text) - tight - upper - wide


def estimate(text: str) -> int:
    """The planning estimate. Aimed at the truth, with a small margin over it --
    NOT at a worst case, because every token it over-counts is material thrown
    away that would have fit."""
    tight, upper, wide, loose = classes(text)
    return int(tight * 0.80 + upper / 2.1 + wide * 0.95 + loose / 3.8) + 8


def floor_tokens(text: str) -> int:
    """The fewest tokens this text could possibly be, for detecting a prompt the
    runtime cut behind our back. It must NEVER exceed the real count, or a
    working request is reported as truncated. The binding case is long plain
    English (measured 5.08 characters a token); 8.0 leaves room for text more
    compressible than anything measured here."""
    return int(len(text) / 8.0)


def main() -> int:
    global ENVELOPE
    ENVELOPE = count("x")
    print(f"model: {MODEL}   chat envelope: {ENVELOPE} tokens around a 1-character message\n")
    print(f"{'sample':<30}{'chars':>7}{'tight':>7}{'upper':>7}{'wide':>6}{'tokens':>7}{'ch/tok':>8}{'est':>7}{'est/act':>9}")
    print("-" * 78)
    worst, worst_name = 99.0, ""
    rows = []
    for name, text in SAMPLES.items():
        chars = len(text)
        tight, upper, wide, loose = classes(text)
        tokens = count(text) - ENVELOPE + 1
        if tokens <= 0:
            print(f"{name:<30}{chars:>7}{tight:>7}{upper:>7}{wide:>6}{'FAILED':>7}")
            continue
        est = estimate(text)
        ratio = est / tokens
        rows.append((name, chars, wide, tokens, est, ratio, floor_tokens(text) / tokens))
        if ratio < worst:
            worst, worst_name = ratio, name
        print(f"{name:<30}{chars:>7}{tight:>7}{upper:>7}{wide:>6}{tokens:>7}{chars / tokens:>8.2f}{est:>7}{ratio:>9.2f}")
    print("-" * 78)
    mean = sum(r[5] for r in rows) / len(rows) if rows else 0
    over = max(r[5] for r in rows) if rows else 0
    print(f"\nestimate/actual: worst {worst:.2f} on '{worst_name}', mean {mean:.2f}, most {over:.2f}")
    print("  The estimate decides whether to trim. Near 1.0 across the board is what is wanted:")
    print("  under-counting sends a request that may not fit (the runtime cuts it, and the")
    print("  check below catches that); over-counting throws away material that would have fit.")
    worst_floor = max(r[6] for r in rows) if rows else 0
    bad = [r[0] for r in rows if r[6] >= 1.0]
    print(f"\nfloor/actual:    highest {worst_floor:.2f}"
          f"   {'-- SAFE (never exceeds the real count)' if not bad else '-- UNSAFE on ' + ', '.join(bad)}")
    print("  The floor only ever says 'the runtime cut this'. It must never be able to say that")
    print("  about a request that went through whole, so it has to stay under every real count.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
