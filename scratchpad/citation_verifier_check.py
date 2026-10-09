"""'Verified' is earned: every marker, authority, citation and quotation is checked.

    python Backend/scratchpad/citation_verifier_check.py

The failure this guards against: an answer that cites `[E1]` once, then names a
judgment nobody retrieved with a citation that does not exist, used to be shown
with a green Verified badge.

Risk register: EX-005, AI-001, AI-002, RES-005, RES-007, QUAL-002, QUAL-006, QUAL-007, QUAL-008. Reads the corpus for two
lookups and writes nothing.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from authz_fixture import Suite  # noqa: E402

from Backend.db import fetch_one  # noqa: E402
from Backend.orchestration import validation  # noqa: E402
from Backend.orchestration.contracts import JobStatus  # noqa: E402
from Backend.rag import citation_verifier as cv  # noqa: E402
from Backend.rag.hallucination_guard import guard_answer  # noqa: E402
from Backend.rag.verification_report import build_verification_report  # noqa: E402

s = Suite("citation verifier")

EVIDENCE = [
    {"evidence_id": "E1", "case_uid": "c-1", "case_title": "Arnesh Kumar v. State of Bihar",
     "citation": "(2014) 8 SCC 273", "paragraph_id": "p-1", "paragraph_number": 7,
     "text": "We believe that no arrest should be made only because the offence is non-bailable and cognizable "
             "and therefore, lawful for the police officers to do so. The existence of the power to arrest is one "
             "thing, the justification for the exercise of it is quite another."},
    {"evidence_id": "E2", "case_uid": "c-1", "case_title": "Arnesh Kumar v. State of Bihar",
     "citation": "(2014) 8 SCC 273", "paragraph_id": "p-2", "paragraph_number": 11,
     "text": "In Joginder Kumar v. State of U.P., (1994) 4 SCC 260, this Court held that an arrest cannot be "
             "made in a routine manner on a mere allegation of commission of an offence."},
]

#: The corpus, for these checks: one real judgment that is not in the evidence.
REAL_ELSEWHERE = "Siddharam Satlingappa Mhetre v. State of Maharashtra"
looked = {"authority": [], "citation": []}


def stub() -> cv.Corpus:
    def authority(a):
        looked["authority"].append(a.text)
        return "mhetre" in a.text.lower()

    def citation(c):
        looked["citation"].append(c)
        return c.replace(" ", "") == "(2011)1SCC694"

    return cv.Corpus(authority=authority, citation=citation)


def run(answer: str, evidence=None, corpus=None) -> dict:
    return cv.verify(answer, EVIDENCE if evidence is None else evidence, corpus=corpus or stub())


try:
    s.section("reading an answer")
    names = [a.text for a in cv.authorities_in(
        "In Arnesh Kumar v. State of Bihar the Court relied on Joginder Kumar vs State of U.P. and on "
        "D.K. Basu versus State of West Bengal. The court held v the accused nothing.")]
    s.check("case names are found in all three spellings of 'v'", len(names) == 3 and any("Basu" in n for n in names),
            names)
    s.check("…and lower-case prose around a 'v' is not a case", not any("court held" in n.lower() for n in names), names)
    cites = cv.citations_in("See (2014) 8 SCC 273, AIR 1973 SC 1461, 2020 SCC OnLine SC 964, [2019] 3 SCR 45, "
                            "2023 INSC 812 and (2015) 3 SCC (Cri) 100.")
    s.check("reporter citations are found in every common form", len(cites) == 6, cites)
    quotes = cv.quotations_in('The Court said "the existence of the power to arrest is one thing" and called it '
                              '"routine". It added “the justification for the exercise of it is quite another”.')
    s.check("a quoted passage is read, straight or curly; a quoted word is not", len(quotes) == 2, quotes)
    # A short quoted term between two quotations, all in straight quotes. The
    # term's closing mark used to be read as an opening one, so the prose up to
    # the next quotation was "quoted" — and, not being in any source, made a
    # sound answer unverified. Found by a real model's answer, not by a test.
    paired = cv.quotations_in('It is "bail sought in anticipation of an arrest" and needs a "special case" for the '
                              'exercise of the power to grant it, which the Court called "an extraordinary remedy '
                              'to be used with care".')
    s.check("the words between two quotations are not themselves a quotation",
            paired == ["bail sought in anticipation of an arrest", "an extraordinary remedy to be used with care"], paired)

    s.section("an answer that says only what its sources say")
    good = ('The Court held that an arrest is not automatic merely because an offence is non-bailable [E1]. '
            'It said "the existence of the power to arrest is one thing, the justification for the exercise of it '
            'is quite another" [E1], relying on Joginder Kumar v. State of U.P., (1994) 4 SCC 260 [E2]. '
            'Arnesh Kumar v. State of Bihar, (2014) 8 SCC 273 is the governing authority [E1].')
    out = run(good)
    s.check("it is verified", out["status"] == cv.VERIFIED, out["unsupported"])
    s.check("…every authority, citation and quotation was checked",
            out["checks"]["authorities_checked"] == 2 and out["checks"]["citations_checked"] == 2
            and out["checks"]["quotations_checked"] == 1 and out["checks"]["markers_cited"] == 2, out["checks"])
    s.check("…against the evidence alone: the corpus was not asked", looked == {"authority": [], "citation": []}, looked)
    s.check("a case the passages themselves cite counts as in the evidence",
            next(a for a in out["authorities"] if "Joginder" in a["text"])["where"] == "evidence")
    reversed_title = run("State of Bihar v. Arnesh Kumar was decided on the question of arrest [E1].")
    s.check("the parties in the other order are still the same case", reversed_title["status"] == cv.VERIFIED,
            reversed_title["unsupported"])
    elided = run('The Court said "no arrest should be made only because the offence is non-bailable … lawful for '
                 'the police officers to do so" [E1].')
    s.check("a quotation with its middle elided is found by its parts", elided["status"] == cv.VERIFIED,
            elided["unsupported"])
    spaced = run('It held:  "The existence of the power   to arrest is one thing, the justification for the '
                 'exercise of it is quite another." [E1]')
    s.check("spacing, case and punctuation do not defeat a real quotation", spaced["status"] == cv.VERIFIED)

    s.section("what used to pass as Verified")
    fabricated = run("Bail is the rule [E1]. This was settled in Ramesh Sharma v. Union Territory of Lakshadweep, "
                     "(2031) 9 SCC 412.")
    s.check("a judgment that exists nowhere makes the answer unverified", fabricated["status"] == cv.UNVERIFIED,
            fabricated["status"])
    s.check("…and it is named, so the reader knows what to distrust",
            any("Ramesh Sharma" in u and "not found" in u for u in fabricated["unsupported"]), fabricated["unsupported"])
    s.check("…as is the citation", any("(2031) 9 SCC 412" in u for u in fabricated["unsupported"]))
    s.check("…and the corpus was asked before saying so", any("Ramesh Sharma" in a for a in looked["authority"])
            and "(2031) 9 SCC 412" in looked["citation"], looked)
    misquote = run('The Court said "an arrest must always follow the registration of a first information report" [E1].')
    s.check("a quotation the source does not contain makes it unverified", misquote["status"] == cv.UNVERIFIED
            and misquote["checks"]["quotations_missing"] == 1, misquote["checks"])
    phantom = run("An arrest is not automatic [E1]. The power is discretionary [E7].")
    s.check("a marker with no passage behind it makes it unverified", phantom["status"] == cv.UNVERIFIED
            and phantom["checks"]["markers_unknown"] == 1 and any("[E7]" in u for u in phantom["unsupported"]),
            phantom["unsupported"])
    bare = run("An arrest is not automatic merely because the offence is non-bailable.")
    s.check("an answer that cites nothing is unverified", bare["status"] == cv.UNVERIFIED
            and bare["checks"]["markers_cited"] == 0)

    s.section("real, but not from the passages")
    outside = run(f"An arrest is not automatic [E1]. See also {REAL_ELSEWHERE}, (2011) 1 SCC 694.")
    s.check("a real judgment the passages do not mention is partially verified", outside["status"] == cv.PARTIAL,
            outside["status"])
    s.check("…and says exactly that", any("real judgment" in u and "Mhetre" in u for u in outside["unsupported"])
            and next(a for a in outside["authorities"] if "Mhetre" in a["text"])["where"] == "corpus",
            outside["unsupported"])
    unreachable = run(f"An arrest is not automatic [E1]. See {REAL_ELSEWHERE}.",
                      corpus=cv.Corpus(authority=lambda a: (_ for _ in ()).throw(RuntimeError("db down"))))
    s.check("a lookup that fails is 'could not be checked', never 'verified'", unreachable["status"] == cv.PARTIAL
            and any("could not be checked" in u for u in unreachable["unsupported"]), unreachable)
    many = " ".join(f"Party{chr(65 + i)} Singh v. State of Region{chr(65 + i)} applies." for i in range(12))
    capped = cv.verify("An arrest is not automatic [E1]. " + many, EVIDENCE,
                       corpus=cv.Corpus(authority=lambda a: True, citation=lambda c: True))
    s.check("corpus lookups are capped, and the rest are reported as unchecked",
            sum(1 for u in capped["unsupported"] if "could not be checked" in u) == 12 - cv.MAX_CORPUS_LOOKUPS
            and capped["status"] == cv.PARTIAL, len(capped["unsupported"]))

    s.section("the guard and the job verdict carry it")
    guarded = guard_answer(good, EVIDENCE, corpus=stub())
    s.check("a checked answer is verified", guarded["verification_status"] == "verified" and guarded["allowed"])
    guarded = guard_answer("Bail is the rule [E1]. See Ramesh Sharma v. Union Territory of Lakshadweep.", EVIDENCE,
                           corpus=stub())
    report = build_verification_report(guarded["answer"], EVIDENCE, guarded=guarded)
    s.check("a fabricated authority is unverified, and the report lists it",
            report["verification_status"] == "unverified" and report["answer_allowed"] is True
            and any("Ramesh Sharma" in c for c in report["unsupported_claims"])
            and report["checks"]["authorities_unsupported"] == 1, report)
    no_anchor = [{**e, "paragraph_id": None, "paragraph_number": None} for e in EVIDENCE]
    guarded = guard_answer(good, no_anchor, corpus=stub())
    s.check("passages the reader cannot open cap the answer at partially verified",
            guarded["verification_status"] == "partially_verified", guarded["verification_status"])
    guarded = guard_answer(good, EVIDENCE, expected_case_uid="another-case", corpus=stub())
    s.check("evidence from a different case is no evidence", guarded["verification_status"] == "insufficient_evidence"
            and guarded["allowed"] is False)
    s.check("no evidence at all is still insufficient, never unverified",
            guard_answer("Anything [E1].", [], corpus=stub())["verification_status"] == "insufficient_evidence")
    for level, status in (("verified", JobStatus.SUCCEEDED), ("partially_verified", JobStatus.DEGRADED),
                          ("unverified", JobStatus.DEGRADED), ("weak", JobStatus.DEGRADED)):
        verdict = validation.grounded({"status": "ok", "answer": "x [E1]", "evidence": EVIDENCE,
                                       "verification": {"verification_status": level}})
        s.check(f"{level} → {status.value}, recorded as itself",
                verdict.status is status and verdict.validation_status == level, verdict)
    verdict = validation.grounded({"status": "ok", "answer": "x", "evidence": EVIDENCE,
                                   "verification": {"verification_status": "splendid"}})
    s.check("a status nobody defined is recorded as unverified, never as success",
            verdict.status is JobStatus.DEGRADED and verdict.validation_status == "unverified")

    s.section("the corpus lookups themselves")
    row = fetch_one("SELECT petitioner, respondent, primary_citation FROM legal_cases WHERE petitioner ~ '^[A-Z][a-z]+ ' "
                    "AND respondent ~ '^[A-Z][a-z]+' AND length(petitioner) BETWEEN 8 AND 40 "
                    "AND length(respondent) BETWEEN 8 AND 40 AND primary_citation IS NOT NULL LIMIT 1")
    if row:
        mention = cv.authorities_in(f"{row['petitioner']} v. {row['respondent']} is relevant.")
        s.check("a judgment that is in the corpus is found by its parties",
                bool(mention) and cv._corpus_has_authority(mention[0]), (row["petitioner"], row["respondent"]))
        s.check("…and by its citation", cv._corpus_has_citation(row["primary_citation"]), row["primary_citation"])
    else:
        s.check("the corpus has a judgment to look up", False, "no suitable row")
    invented = cv.authorities_in("Zyxwvut Qponmlk v. Hgfedcba Rqponml is relevant.")[0]
    s.check("an invented judgment is not", cv._corpus_has_authority(invented) is False)
    s.check("…nor an invented citation", cv._corpus_has_citation("(2031) 9 SCC 412") is False)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish()
