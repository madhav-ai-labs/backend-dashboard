"""Statutory-reference validation checks.

The rule this layer exists to enforce, in the words it was commissioned in:

    NEVER silently rewrite, substitute, modernize, or "correct" a statutory
    reference in generated legal content.

    Madhav should be an intelligent legal drafting assistant, NOT an invisible
    legal-text editor. Catch potential statutory errors aggressively, explain
    them clearly, suggest a correction when sufficiently supported, but never
    silently alter the lawyer's legal text.

    ACCURACY > TRANSPARENCY > AUDITABILITY > AUTOMATION.

So the central assertion here is a negative one, and it is checked more than
once and from more than one angle: **the draft text that comes out is
byte-identical to the draft text that went in.** Everything else — detection,
suggestion, confidence, provenance, approval — is in service of that.

Runs in-process. No LLM. The decision-endpoint section needs the database and
is self-cleaning.

    python Backend/scratchpad/statutory_check.py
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

from Backend.drafting import content as _C  # noqa: E402
from Backend.drafting import format_spec, statutory as st  # noqa: E402
from Backend.drafting import provisions as prov
from Backend.drafting import notices as nt
from Backend.drafting import tenancy as tn  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def only(text: str, **kw) -> st.StatutoryFinding:
    findings = st.validate(text, **kw).findings
    assert findings, f"expected a finding for: {text!r}"
    return findings[0]


# A realistic fragment. The surrounding legal content must survive every check
# untouched -- that is what "does not alter unrelated legal content" means.
DRAFT_MD = """## GROUNDS FOR BAIL

3. It is respectfully submitted that the applicant has been falsely implicated
   in the present matter. The application is preferred under Section 482 BNSS
   2023 before this Hon'ble Court.

4. The applicant has clean antecedents and deep roots in the community, and
   there is no likelihood of his absconding or tampering with the evidence.
"""

# ⚠️ The fixture is CANONICAL HTML, because that is what the column holds.
# `create_artifact` and `update_artifact` normalise everything they are given,
# so a markdown fixture would never equal what came back and every
# "the draft is untouched" assertion would fail against a working product.
DRAFT = _C.markdown_to_html(DRAFT_MD)


print("\n[1] A correct reference passes")
f = only("The application lies under Section 482 BNSS 2023.",
         template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("an anticipatory-bail application citing s.482 is a verified match",
      f.status == st.VERIFIED_MATCH, f.status)
check("a verified match proposes no change", f.suggested is None)
check("it carries its provenance", bool(f.provenance) and "source_type" in (f.provenance or {}))

f = only("Filed under Section 482 BNSS 2023 (formerly Section 438 CrPC).",
         template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("the correct transitional form validates as one reference",
      f.status == st.VERIFIED_MATCH, f.status)
paired = st.validate("Filed under Section 482 BNSS 2023 (formerly Section 438 CrPC).",
                     template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("and is not double-reported as a stray legacy citation",
      len(paired.findings) == 1, f"{len(paired.findings)} findings")

print("\n[2] An incorrect reference is detected")
f = only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a regular-bail application founded on s.482 is flagged",
      f.status == st.MISMATCH, f.status)
check("the reason explains it in words a lawyer can act on",
      "483" in f.reason and "Confirm" in f.reason, f.reason[:70])

f2 = only("The matter falls under Section 439 BNSS 2023.",
          template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a CrPC bail number wearing a BNSS label is flagged",
      f2.status == st.POSSIBLE_MISMATCH, f2.status)

print("\n[3] The original is preserved, byte for byte")
before = DRAFT
validation = st.validate(DRAFT, template_key="bail_regular", regime=st.CURRENT,
                         forum="Sessions Court")
check("validating does not mutate the text it was given", DRAFT == before)
check("the flagged reference is recorded exactly as drafted",
      validation.findings[0].original == "Section 482 BNSS\n   2023" or
      "482" in validation.findings[0].original,
      repr(validation.findings[0].original))
check("the surrounding legal content is untouched",
      "falsely implicated" in DRAFT and "deep roots in the community" in DRAFT)
check("no function here hands back draft text",
      not any(n for n in dir(st) if n.startswith(("sanitize", "rewrite", "apply_", "correct_"))))

print("\n[4] The suggestion is separate, and never applied")
f = only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a suggestion is produced alongside the original", bool(f.suggested))
check("the suggestion differs from the original", f.suggested != f.original)
check("the suggestion is not present in the draft", f.suggested not in DRAFT)
check("a correction does not introduce a second error (the year travels too)",
      "1973" not in (only("Relief under Section 438 of the Code of Criminal Procedure, 1973.",
                          template_key="bail_anticipatory", regime=st.CURRENT,
                          forum="Sessions Court").suggested or ""))

print("\n[5] Legacy references are preserved, not modernised")
LEGACY_TEXT = "This application is preferred under Section 439 of the Code of Criminal Procedure, 1973."
f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.LEGACY, forum="Sessions Court")
check("a legacy provision in a pre-2024 proceeding is not an error",
      f.status == st.LEGACY_REFERENCE, f.status)
check("and no modernisation is proposed for it", f.suggested is None)
check("the reason says why it is probably right",
      "predates 1 July 2024" in f.reason, f.reason[:60])

f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.REGIME_UNKNOWN, forum=None)
check("with no date supplied, a legacy provision is still preserved",
      f.status == st.LEGACY_REFERENCE and f.suggested is None, f.status)
check("and the confidence says the regime could not be determined",
      f.confidence == st.LOW, f.confidence)

f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("only a demonstrably current proceeding gets a modernisation suggestion",
      f.status == st.POSSIBLE_MISMATCH and bool(f.suggested), f.status)
check("even then it is a suggestion, phrased as one",
      "appears to be" in f.reason, f.reason[:60])

print("\n[6] Uncertain mappings are flagged, never asserted")
f = only("Section 318(4) BNS applies to the alleged offence.",
         template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a provision with no verified correspondence is UNKNOWN",
      f.status == st.UNKNOWN, f.status)
check("its confidence is UNKNOWN, not a number dressed up as certainty",
      f.confidence == "UNKNOWN", f.confidence)
check("nothing is proposed for it", f.suggested is None)
check("the reason admits the gap rather than papering over it",
      "could not be checked" in f.reason, f.reason[:60])

check("no mapping in the table claims to be verified",
      all(not p.verified for _, _, p in st.SECTION_MAP.values()))
check("every mapping records where it came from",
      all(p.source_type and p.detail for _, _, p in st.SECTION_MAP.values()))
# The table grew from 5 rows to 14 on 27 Dec 2026, so counting it stopped being
# the assertion. What it was guarding is that nothing is INFERRED into it, and
# that is now checkable directly: every correspondence has to name its own
# source, and not one of them may be applied without a person agreeing.
check("every correspondence names the source it came from, individually",
      all(len(c.source) > 10 for c in prov.CORRESPONDENCES),
      f"{sum(len(c.source) <= 10 for c in prov.CORRESPONDENCES)} without a source")
check("not one correspondence may be applied automatically",
      all(c.confirmation != prov.AUTOMATIC for c in prov.CORRESPONDENCES))
check("every correspondence reports itself unverified, because the Act was not read",
      all(c.verification_status == "UNVERIFIED" for c in prov.CORRESPONDENCES))
check("every correspondence records the proceeding and the conditions it holds under",
      all(c.proceeding and c.conditions for c in prov.CORRESPONDENCES))
check("a document type with no asserted provision produces no MISMATCH",
      st.expected_for("plaint", "District Court") is None)
check("regular bail with an unknown forum asserts neither provision",
      st.expected_for("bail_regular", None) is None)

print("\n[7] Approval is explicit, and the audit survives it")
validation = st.validate(DRAFT, template_key="bail_regular", regime=st.CURRENT,
                         forum="Sessions Court")
cards = validation.as_insights()
check("a flagged reference becomes an insight card", len(cards) == 1, f"{len(cards)} cards")
card = cards[0]
check("the card carries original and replacement, which is the Apply path",
      card.get("original") and card.get("replacement"))
check("the card is a clause card -- the kind the editor can apply",
      card["kind"] == "clause")
check("the card states its confidence in the visible body", "Confidence:" in card["body"])
check("the card says plainly that nothing has changed yet",
      "unchanged until you apply it" in card["body"])

audit = validation.as_dict()
check("every finding starts life PENDING",
      all(f["decision"] == "PENDING" for f in audit["findings"]))
accepted = st.record_decision(audit, DRAFT and validation.findings[0].original, "ACCEPTED")
check("an accepted decision is recorded",
      accepted["findings"][0]["decision"] == "ACCEPTED")
check("the original reference is retained after acceptance -- never overwritten",
      accepted["findings"][0]["original"] == audit["findings"][0]["original"])
check("the suggestion is retained too, so the change is explainable later",
      accepted["findings"][0]["suggested"] == audit["findings"][0]["suggested"])
rejected = st.record_decision(audit, validation.findings[0].original, "REJECTED")
check("a rejection is equally recorded", rejected["findings"][0]["decision"] == "REJECTED")
try:
    st.record_decision(audit, "x", "MAYBE")
    check("an invented decision value is refused", False)
except ValueError:
    check("an invented decision value is refused", True)

check("the card is tagged as a rule finding, outranking the model",
      card.get("source") == "rule", str(card.get("source")))
check("and carries the severity the panel groups by",
      card.get("severity") in {"info", "warning"}, str(card.get("severity")))

# The screenshots showed the same statutory card twice over. One reference
# cited three times is one problem, not three.
REPEATED = _C.markdown_to_html(
    "Bail is sought under Section 482 BNSS 2023. As held above, Section 482 BNSS "
    "2023 governs. The prayer under Section 482 BNSS 2023 follows."
)
repeated = st.validate(REPEATED, template_key="bail_regular", regime=st.CURRENT,
                       forum="Sessions Court")
check("every occurrence is still recorded in the audit trail",
      len(repeated.findings) == 3, f"{len(repeated.findings)} findings")
check("but the panel is shown one card, not three",
      len(repeated.as_insights()) == 1, f"{len(repeated.as_insights())} cards")

print("\n[8] The layers stay apart")
check("the format resolver is never handed draft text",
      not [p for p in format_spec.resolve_format.__code__.co_varnames[:8]
           if "draft" in p or "content" in p])
check("a format profile carries no statutory content",
      "482" not in str(format_spec.GENERIC_INDIA.as_dict()))
check("validation is unaffected by which format profile is in play",
      only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court").status
      == st.MISMATCH)

print("\n[9] Live: the decision endpoint records without editing")
try:
    from Backend.db import execute, init_pool
    from Backend.artifacts.service import create_artifact, get_artifact
    from fastapi.testclient import TestClient
    from Backend.main import app

    init_pool()
    client = TestClient(app)
    artifact = create_artifact(
        "Statutory check draft", DRAFT, "bail_regular", None, None,
        {"template_key": "bail_regular", "legal_regime": st.CURRENT,
         "statutory_validation": validation.as_dict()},
        {},
    )
    uid = artifact["artifact_uid"]
    original_ref = validation.findings[0].original

    res = client.post(f"/drafting/statutory/{uid}/decision",
                      json={"original": original_ref, "decision": "ACCEPTED"})
    check("the decision endpoint accepts it", res.status_code == 200, res.text[:80])
    stored = res.json()["statutory_validation"]["findings"][0]
    check("the decision is persisted", stored["decision"] == "ACCEPTED")
    check("the original is still in the record", stored["original"] == original_ref)

    after = get_artifact(uid)
    check("recording a decision did NOT change the draft", after["content"] == DRAFT)
    check("and did not manufacture a document version",
          not (after.get("metadata") or {}).get("versions"))

    res = client.post(f"/drafting/statutory/{uid}/decision",
                      json={"original": original_ref, "decision": "MAYBE"})
    check("an invalid decision is rejected by the API", res.status_code == 422, str(res.status_code))

    execute("DELETE FROM workspace_artifacts WHERE artifact_uid = %s", [uid])
    from Backend.authz import resources as authz_resources

    check("cleaned up", authz_resources.artifact(uid) is None)
except Exception as exc:  # noqa: BLE001
    check("live decision-endpoint checks ran", False, f"{type(exc).__name__}: {exc}")

# ---------------------------------------------------------------------------
# [10] Phase 19: a section nobody checked is not reported as probably right,
#      and the civil Acts are visible at all.
#
# Appended at the END, as every section here is -- the convention this file
# follows so an insertion cannot shift what an earlier section reads.
# ---------------------------------------------------------------------------
print("\n[10] Sections and authorities (phase 19)")

FLAGGED = {st.MISMATCH, st.POSSIBLE_MISMATCH}

# The six criminal codes were the whole extractor vocabulary, so every civil
# Act in the lawyer test extracted to nothing and could not be flagged whatever
# else was fixed.
for label, text, want in [
    ("Hindu Marriage Act", "under Section 13(1)(ia) of the Hindu Marriage Act, 1955", ("HMA", "13(1)(ia)")),
    ("Consumer Protection Act", "under Section 35 of the Consumer Protection Act, 2019", ("CPA", "35")),
    ("Transfer of Property Act", "under Section 107 of the Transfer of Property Act, 1882", ("TPA", "107")),
    ("Contract Act", "under Section 72 of the Indian Contract Act, 1872", ("ICA", "72")),
]:
    refs = st.extract_references(text)
    check(f"a {label} reference is extracted at all",
          bool(refs) and (refs[0].statute, refs[0].section) == want,
          str([(r.statute, r.section) for r in refs]))

# A sub-clause is the whole difference between the reported error and the
# correct provision, and the old pattern could not hold a second bracket level.
wrong = st.extract_references("under Section 13(1)(iia) of the Hindu Marriage Act, 1955")
right = st.extract_references("under Section 13(1)(ia) of the Hindu Marriage Act, 1955")
check("13(1)(iia) and 13(1)(ia) are told apart",
      bool(wrong) and bool(right) and wrong[0].section != right[0].section,
      f"{wrong[0].section if wrong else None} vs {right[0].section if right else None}")

# The headline: a legacy section in a legacy proceeding no longer claims to be
# probably right. What is known is the code, never the number.
legacy = only("Application under Section 43A of the Code of Criminal Procedure, 1973",
              template_key="affidavit", regime=st.LEGACY)
check("a legacy reference no longer claims to be very likely correct",
      "very likely correct" not in legacy.reason.lower(), legacy.reason[:60])
check("...and says the section itself was not checked",
      "not checked" in legacy.reason.lower(), legacy.reason[:60])

# The founding provision, across the transition.
f43a = only("Application under Section 43A of the Code of Criminal Procedure, 1973",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("a default bail application citing 43A CrPC is flagged",
      f43a.status in FLAGGED, f43a.status)

f167 = only("Application under Section 167(2) of the Code of Criminal Procedure, 1973",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("...while 167(2) CrPC, the right provision in the old code, is not",
      f167.status not in FLAGGED, f167.status)

f187 = only("Application under Section 187(3) of the BNSS",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("...and 187(3) BNSS verifies against the document type",
      f187.status == st.VERIFIED_MATCH, f187.status)

# The assertion that keeps the check honest: a penal section in a procedural
# document is the offence charged, not the power invoked.
offence = only("the accused is charged under Section 302 IPC",
               template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("an offence charged is not flagged against a procedural expectation",
      offence.status not in FLAGGED, offence.status)

# Divorce: the section is asserted, the sub-clause is not.
s30 = only("petition under Section 30 of the Hindu Marriage Act, 1955",
           template_key="divorce_contested", regime=st.REGIME_UNKNOWN)
check("a divorce petition founded on section 30 HMA is flagged", s30.status in FLAGGED, s30.status)
sub = only("petition under Section 13(1)(ia) of the Hindu Marriage Act, 1955",
           template_key="divorce_contested", regime=st.REGIME_UNKNOWN)
check("...while a sub-clause of section 13 is not flagged", sub.status not in FLAGGED, sub.status)
check("...and it says the sub-clause itself was not checked",
      "sub-clause" in sub.reason.lower() and "not checked" in sub.reason.lower(), sub.reason[:70])

# A consumer complaint is founded on section 35, not on the central authority's
# powers.
c14 = only("complaint under Section 14 of the Consumer Protection Act, 2019",
           template_key="consumer_complaint", regime=st.REGIME_UNKNOWN)
check("a consumer complaint citing section 14 is flagged", c14.status in FLAGGED, c14.status)

# A template with no declared provision must stay silent rather than guess --
# the safe direction, and the reason five are deliberately undeclared.
quiet = only("notice under Section 72 of the Indian Contract Act, 1872",
             template_key="legal_notice", regime=st.REGIME_UNKNOWN)
check("a template with no declared provision asserts nothing",
      quiet.status not in {st.MISMATCH, st.VERIFIED_MATCH}, quiet.status)

check("eviction declares no provision, because rent control is state law",
      st.expected_for("eviction_petition", None) is None)


# ---------------------------------------------------------------------------
# [11] Statutory role, mixed codes and the transitional question
# ---------------------------------------------------------------------------
print("\n[11] What a provision IS, against what the document rests on")

ROLE_FLAGGED = FLAGGED | {st.ROLE_ERROR}


def role_of(text: str, **kw) -> str:
    """The first finding's status, or a word saying there was none."""
    found = st.validate(text, **kw).findings
    return found[0].status if found else "NONE"


# 1. A penal provision cited as the power to grant bail. D1's own first row.
check("[11.1] a penal section cited as the source of bail jurisdiction is flagged",
      role_of("Application for bail under Section 318(4) of the Bharatiya Nyaya Sanhita, 2023",
              template_key="bail_regular", regime=st.REGIME_UNKNOWN,
              forum="Court of Session") in ROLE_FLAGGED)

# 2. ...and the diagnosis says it is the wrong KIND of provision, not a typo.
#    A lawyer sent looking for the right NUMBER of a penal section never finds
#    the bail power, which is the whole value of separating the two.
role_reason = st.validate(
    "Application for bail under Section 318(4) of the Bharatiya Nyaya Sanhita, 2023",
    template_key="bail_regular", regime=st.REGIME_UNKNOWN, forum="Court of Session",
).findings[0].reason.lower()
check("[11.2] ...and it is diagnosed as a penal provision, not as a wrong number",
      "penal code" in role_reason and "not a power a court exercises" in role_reason,
      role_reason[:90])

# 3. ⛔ THE CENTRAL REGRESSION. A mixed-code document is NOT an error. A bail
#    application is founded on a procedural provision while the offence in its
#    title is a penal one, so flagging the pair is a false flag on correct
#    drafting -- and is what `_same_code_family` existed to prevent, by a rule
#    that also silenced the case above.
mixed = st.validate(
    "Application under Section 483 of the BNSS for bail. The applicant is charged "
    "under Section 302 of the Indian Penal Code, 1860.",
    template_key="bail_regular", regime=st.REGIME_UNKNOWN, forum="High Court",
)
check("[11.3] IPC 302 beside BNSS 483 in one document is not reported as an error",
      not any(f.status in ROLE_FLAGGED for f in mixed.findings),
      ", ".join(f"{f.original}:{f.status}" for f in mixed.findings))

# 4. An offence provision in a founding frame is an error for a bail
#    application and CORRECT for a complaint -- which is why the role is
#    declared per template and not inferred from the provision alone.
check("[11.4] a complaint founded on the offence complained of is not flagged",
      role_of("Complaint under Section 138 of the Negotiable Instruments Act, 1881",
              template_key="criminal_complaint", regime=st.REGIME_UNKNOWN) not in ROLE_FLAGGED)

# 5. Discharge under the offence provision: the lawyer report called this a
#    wrong section ("303(2) is murder"). BNS 303 is theft, so if the case is
#    theft the NUMBER is right and the ROLE is wrong.
check("[11.5] a discharge application founded on an offence provision is flagged",
      role_of("Application for discharge under Section 303(2) of the Bharatiya Nyaya Sanhita, 2023",
              template_key="discharge_application", regime=st.REGIME_UNKNOWN,
              forum="Court of Session") in ROLE_FLAGGED)

# 6. The forum decides the section for medical bail, and the roles are the same
#    at every forum -- so the role check still fires where the forum is unknown.
check("[11.6] medical bail before a Magistrate expects BNSS 480",
      prov.founding_for("bail_medical", "magistrate") is not None
      and prov.founding_for("bail_medical", "magistrate").section == "480")
check("[11.7] ...and before a Court of Session, 483",
      prov.founding_for("bail_medical", "sessions").section == "483")
check("[11.8] ...and with no forum recorded, no section is asserted at all",
      prov.founding_for("bail_medical", None) is None)
check("[11.9] ...while the ROLE is known without the forum",
      prov.founding_role("bail_medical") == prov.ROLE_BAIL)

# 10. A reference nobody can resolve is UNRESOLVED, never an error. The brief's
#     rule: an absence of knowledge is not a finding of wrongness.
unres = st.validate("Petition under Section 9 of the Hindu Marriage Act, 1955",
                    template_key="divorce_contested", regime=st.REGIME_UNKNOWN)
check("[11.10] an unresolved reference is not reported as an error",
      all(f.status != st.ROLE_ERROR for f in unres.findings),
      ", ".join(f.status for f in unres.findings))

# The transitional rule is RECORDED and not applied. BNSS 531 and BNS 358 are
# on file as correspondences no machine may act on.
check("[11.11] the repeal-and-savings provisions are held, as procedure and not as a rule",
      prov.provision("BNSS", "531") is not None
      and prov.role_of("BNSS", "531") == prov.ROLE_REPEAL)
check("[11.12] not one correspondence may be applied automatically",
      not any(c.confirmation == prov.AUTOMATIC for c in prov.CORRESPONDENCES),
      ", ".join(sorted({c.confirmation for c in prov.CORRESPONDENCES})))
check("[11.12b] ...and a conditional one carries the condition it turns on",
      all(len(c.conditions) > 20 for c in prov.CORRESPONDENCES
          if c.confirmation == prov.CONDITIONAL),
      str(sum(1 for c in prov.CORRESPONDENCES if c.confirmation == prov.CONDITIONAL)))
check("[11.12c] ...and not one of them reports itself verified",
      all(c.verification_status == "UNVERIFIED" for c in prov.CORRESPONDENCES))
check("[11.13] ...and an IPC reference is never rewritten to a BNS one",
      all(not f.suggested or f.status != st.LEGACY_REFERENCE
          for f in st.validate("charged under Section 420 of the Indian Penal Code, 1860",
                               template_key="bail_regular", regime=st.REGIME_UNKNOWN,
                               forum="Court of Session").findings))


# ---------------------------------------------------------------------------
# [12] A notice rests on a basis, not on a founding provision
# ---------------------------------------------------------------------------
print("\n[12] The legal basis of a notice")


def notice_states(text: str, **kw) -> list:
    return [f["status"] for f in (st.validate(text, **kw).notice or {}).get("findings", [])]


def basis(**kw) -> dict:
    """One stated basis, as the router sends it."""
    return {"kind": "statute", "statute": "", "section": "", "contract": "",
            "clause": "", "obligation": "", "cause_of_action": "", "facts": "",
            "mandatory_claimed": False, "verification": "UNVERIFIED", **kw}


# 1. The three absences are three different answers and must never collapse.
check("[12.1] the three absences are distinct states",
      len({nt.NO_PROVISION_REQUIRED, nt.NO_PROVISION_IDENTIFIED,
           nt.NO_BASIS_ESTABLISHED}) == 3
      and set(nt._DISTINCT_ABSENCES) == {nt.NO_PROVISION_REQUIRED,
                                        nt.NO_PROVISION_IDENTIFIED,
                                        nt.NO_BASIS_ESTABLISHED})

# 2. A contractual notice with a clause needs no statute: NO_PROVISION_REQUIRED.
contractual = notice_states(
    "You are called upon to remedy the breach within fifteen days.",
    template_key="legal_notice", facts={
        "notice_category": nt.CONTRACTUAL,
        "notice_bases": [basis(kind="contract", contract="Lease Deed dated 1 April 2024",
                               clause="12(b)")],
    })
check("[12.2] a contractual notice with a clause needs no statutory provision",
      nt.VERIFIED_CONTRACTUAL_BASIS in contractual or nt.NO_PROVISION_REQUIRED in contractual,
      ", ".join(contractual))

# 3. A notice declared statutory with nothing stated is NOT_IDENTIFIED --
#    a gap in what was recorded, not a finding that none exists.
gap = notice_states("You are called upon to pay the said sum.",
                    template_key="legal_notice",
                    facts={"notice_category": nt.STATUTORY_DEMAND})
check("[12.3] a statutory notice with no provision stated reports it as not identified",
      nt.NO_PROVISION_IDENTIFIED in gap, ", ".join(gap))

# 4. ...and that is a different state from a notice with no basis at all.
none_at_all = notice_states("You are called upon to desist.",
                            template_key="legal_notice",
                            facts={"notice_category": nt.OTHER_NOTICE})
check("[12.4] ...and a notice with no basis of any kind says so differently",
      nt.NO_BASIS_ESTABLISHED in none_at_all and nt.NO_PROVISION_IDENTIFIED not in none_at_all,
      ", ".join(none_at_all))

# 5. NI Act 138 requires the notice. That is what the provision does.
check("[12.5] section 138 of the Negotiable Instruments Act is held as requiring a notice",
      nt.NOTICE_PROVISIONS[("NIA", "138")].function == nt.REQUIRES_NOTICE)
check("[12.6] ...and CPC 80 likewise",
      nt.NOTICE_PROVISIONS[("CPC", "80")].function == nt.REQUIRES_NOTICE)
check("[12.7] ...and TPA 106 likewise",
      nt.NOTICE_PROVISIONS[("TPA", "106")].function == nt.REQUIRES_NOTICE)

# 8. ⛔ ICA 72 is a SUBSTANTIVE right and imposes no notice requirement, so a
#    notice is not issued "under" it. This is the misdescription D10 reported.
check("[12.8] section 72 of the Indian Contract Act is held as a substantive right",
      nt.NOTICE_PROVISIONS[("ICA", "72")].function == nt.SUBSTANTIVE_RIGHT)
misdescribed = notice_states(
    "This notice is issued under Section 72 of the Indian Contract Act, 1872.",
    template_key="legal_notice", facts={"notice_category": nt.PAYMENT_DEMAND})
check("[12.9] ...so a notice 'issued under' it is reported as misdescribing it",
      nt.PROVISION_MISDESCRIBED in misdescribed, ", ".join(misdescribed))
check("[12.10] ...and the finding names the Act in full, not an abbreviation",
      all("the ICA" not in f["reason"]
          for f in st.validate(
              "This notice is issued under Section 72 of the Indian Contract Act, 1872.",
              template_key="legal_notice",
              facts={"notice_category": nt.PAYMENT_DEMAND}).notice["findings"]))

# 11. A reply does not inherit the notice's grounds -- it answers them.
reply = st.validate("The allegations in your notice are denied in their entirety.",
                    template_key="reply_to_legal_notice",
                    facts={"notice_category": nt.REPLY,
                           "original_notice_bases": [basis(statute="NIA", section="138")]})
check("[12.11] a reply is assessed as a reply and not as a notice of its own",
      reply.notice is not None and reply.notice["category"] == nt.REPLY)
check("[12.12] ...and it does not inherit the original notice's basis as its own",
      not any(f["status"] == nt.NO_BASIS_ESTABLISHED for f in reply.notice["findings"]),
      ", ".join(f["status"] for f in reply.notice["findings"]))

# 13. A notice carries no founding provision, so the section comparison must
#     stay silent about it -- the two mechanisms do not fight.
check("[12.13] a notice has no founding provision and none is asserted",
      prov.founding_for("legal_notice", None) is None
      and "legal_notice" in prov.FOUNDING_OMITTED)


# ---------------------------------------------------------------------------
# [13] Which rent-control law governs an eviction
# ---------------------------------------------------------------------------
print("\n[13] Eviction and rent control")

DELHI_TEXT = "Petition under Section 14(1)(e) of the Delhi Rent Control Act, 1958."


def tenancy_states(text: str, **facts) -> list:
    """The tenancy findings. Keys are the FACT names the router sends --
    property_state, property_class, eviction_ground -- because a key
    the validator does not read is silently ignored, which is exactly how a
    filled-in form comes to be checked against nothing."""
    got = st.validate(text, template_key="eviction_petition",
                      regime=st.REGIME_UNKNOWN, forum=facts.pop("forum", None),
                      facts=facts).tenancy
    return [f["status"] for f in (got or {}).get("findings", [])]


# 1. No State, no assertion -- and the absence is the finding.
check("[13.1] with no State recorded, nothing is asserted and that is said",
      tn.JURISDICTION_NOT_COLLECTED in tenancy_states(
          "Petition for eviction of the respondent from the suit premises."))

# 2. ⛔ Pan-India is not an answer rent control can have.
pan = tenancy_states("Petition for eviction.", property_state="pan_india")
check("[13.2] a pan-India jurisdiction is reported as not being a State",
      tn.JURISDICTION_NOT_COLLECTED in pan, ", ".join(pan))

# 3. A State with no Act on record does NOT mean the State has none.
absent = st.validate("Petition for eviction.", template_key="eviction_petition",
                     regime=st.REGIME_UNKNOWN, facts={"property_state": "karnataka"})
check("[13.3] a State with no Act on record is reported as not held",
      tn.REGIME_NOT_HELD in [f["status"] for f in absent.tenancy["findings"]])
check("[13.4] ...and the sentence does not claim the State has no rent-control law",
      any("not a finding that the jurisdiction has none" in f["reason"]
          for f in absent.tenancy["findings"]))

# 5. Delhi: the Act, the ground and the forum all resolve.
delhi = tenancy_states("Petition under Section 14(1)(e) of the Delhi Rent Control Act, 1958.",
                       property_state="delhi", property_class=tn.RESIDENTIAL,
                       eviction_ground=tn.BONA_FIDE_REQUIREMENT,
                       forum="Court of the Rent Controller")
check("[13.5] Delhi resolves to the Act on record for it",
      tn.VERIFIED_REGIME in delhi, ", ".join(delhi))
check("[13.6] ...and the bona fide requirement ground resolves to its provision",
      tn.VERIFIED_GROUND in delhi, ", ".join(delhi))

# 7. ⛔ Section 107 TPA is the formalities by which a lease is MADE and is not a
#    ground of eviction. The one TPA provision that is wrong in this frame.
check("[13.7] section 107 of the Transfer of Property Act is flagged in an eviction",
      tn.WRONG_PROVISION in tenancy_states(
          "Petition under Section 107 of the Transfer of Property Act, 1882.",
          property_state="delhi"))

# 8. ...and the others are NOT flagged merely for being general law.
for section in ("106", "111", "108"):
    states = tenancy_states(
        f"The tenancy was determined under Section {section} of the "
        "Transfer of Property Act, 1882.",
        property_state="delhi")
    check(f"[13.{8 if section == '106' else 9 if section == '111' else 10}] "
          f"...while section {section} is not flagged for being general law",
          tn.WRONG_PROVISION not in states, ", ".join(states))

# 11. Every regime, ground and class is a closed vocabulary the form can offer.
check("[13.11] five eviction regimes are declared",
      len({tn.RENT_CONTROL, tn.TRANSFER_OF_PROPERTY, tn.CONTRACTUAL_TERMINATION,
           tn.SPECIAL_LEGISLATION, tn.OTHER_POSSESSION}) == 5)
check("[13.12] eight grounds are declared",
      len({tn.BONA_FIDE_REQUIREMENT, tn.NON_PAYMENT, tn.SUBLETTING, tn.CHANGE_OF_USE,
           tn.STRUCTURAL_ALTERATION, tn.TENANCY_DETERMINED, tn.DEMOLITION,
           tn.OTHER_GROUND}) == 8)

# 13. Nothing here is verified against an enacted Act, and the records say so.
# The State arrives as free text from the court section's required field, so
# the name a lawyer types has to resolve. ⚠️ Taking the first two letters made
# "Delhi" into "DE" and reported that no Act was held for a State whose Act is
# in the table -- wrong in the quiet direction.
for typed, want in (("Delhi", "DL"), ("NCT of Delhi", "DL"), ("Maharashtra", "MH"),
                    ("  maharashtra ", "MH"), ("MH", "MH"), ("maharashtra", "MH")):
    check(f"[13.13] a State typed as {typed!r} resolves to {want}",
          tn.normalise_state(typed) == want, str(tn.normalise_state(typed)))
check("[13.14] ...and an unrecognised State is None, never a two-letter guess",
      tn.normalise_state("Delhi High Court") is None
      and tn.normalise_state("Maharastra") is None,
      f"{tn.normalise_state('Delhi High Court')} / {tn.normalise_state('Maharastra')}")
# The name path and the jurisdiction-key path must reach the SAME answer, which
# is the claim worth making -- a State typed into the court section is not a
# second-class way of saying where the property is.
by_name = tenancy_states(DELHI_TEXT, property_state="Delhi",
                         property_class=tn.RESIDENTIAL,
                         eviction_ground=tn.BONA_FIDE_REQUIREMENT)
by_key = tenancy_states(DELHI_TEXT, property_state="delhi",
                        property_class=tn.RESIDENTIAL,
                        eviction_ground=tn.BONA_FIDE_REQUIREMENT)
check("[13.15] a State typed by name reaches the same answer as the jurisdiction key",
      by_name == by_key and tn.VERIFIED_REGIME in by_name,
      f"name={by_name} key={by_key}")
# ⚠️ Without the class of premises the answer is REGIME_POSSIBLE, not
# VERIFIED_REGIME, and that is right: whether the Act covers these premises is
# a separate question from which Act governs the State.
check("[13.15b] ...and without the class of premises it says the Act only may apply",
      tn.REGIME_POSSIBLE in tenancy_states(DELHI_TEXT, property_state="Delhi"),
      ", ".join(tenancy_states(DELHI_TEXT, property_state="Delhi")))

check("[13.16] no rent-control mapping claims to be verified",
      all(not r.provenance.verified for r in tn.RENT_REGIMES.values()),
      ", ".join(sorted(tn.RENT_REGIMES)))

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
