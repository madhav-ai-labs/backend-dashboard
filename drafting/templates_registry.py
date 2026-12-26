"""
Drafting template registry — the content layer of the drafting engine.

Keyed by the **frontend catalogue's document ids** (`DRAFTING_CATALOGUE` in
`Frontend/lib/drafting-schema.ts`). That file states the contract explicitly:
"each document's `id` is the real `draft_type` the backend will be built to
accept". Every id there must have an entry here, or `POST /drafting/generate`
will refuse the request rather than silently draft something else — which is
what it used to do (`bail_interim` fuzzy-matched to Counter-Claim at 0.48).

Three specifications govern the shape of an entry:

* `madhav-ai-universal-drafting-studio-master.md` §33/§34 — the four-level
  taxonomy (family / category / type / variant) carried as metadata. The flat
  snake_case key stays the wire contract; the taxonomy is for grouping and
  reporting, not for addressing.
* `Madhav_AI_Legal_Drafting_Template_Format_Specification.md` §4 — the master
  template object, and §7 — every section is MANDATORY, CONDITIONAL, OPTIONAL
  or PROHIBITED rather than one flat list.
* The same spec §22 — REGULAR_BAIL / ANTICIPATORY_BAIL / DEFAULT_BAIL /
  INTERIM_BAIL / SUSPENSION_OF_SENTENCE "should not be one template with only a
  different title". Hence eight separate bail entries, not one with a switch.

This module holds DATA only. Generation lives in `drafting_router.py`,
statutory validation in `statutory.py`, and presentation format in
`format_spec.py` — a format profile must never be a reason to change
substantive legal content (format spec §10, §58).

⚠️ **Act hints name statutes, and name a section number only where this
codebase already asserted one.** Where the section is not established here, the
hint stops at the statute and the prompt's standing rule ("do not invent
statutes, section numbers, procedural facts") carries the rest. A wrong section
number in a filed application is worse than no section number.
"""

from __future__ import annotations

from typing import Any, Iterable

# ---------------------------------------------------------------------------
# Legal regimes (format spec §35 — current / legacy must both be representable)
# ---------------------------------------------------------------------------
#
# A 2019 FIR is an IPC/CrPC/Evidence Act proceeding and does not become a
# BNS/BNSS/BSA proceeding because the application is drafted in 2026. The
# regime a draft is validated against is resolved per request from the incident
# date; these entries say which pair of statutes is in play at all.

CRIMINAL_REGIME: dict[str, dict[str, str]] = {
    "substantive": {"current": "BNS 2023", "legacy": "IPC 1860"},
    "procedural": {"current": "BNSS 2023", "legacy": "CrPC 1973"},
    "evidence": {"current": "BSA 2023", "legacy": "Indian Evidence Act 1872"},
}
CIVIL_REGIME: dict[str, dict[str, str]] = {
    "procedural": {"current": "CPC 1908", "legacy": "CPC 1908"},
    "evidence": {"current": "BSA 2023", "legacy": "Indian Evidence Act 1872"},
}
FAMILY_REGIME: dict[str, dict[str, str]] = {
    "substantive": {"current": "Applicable personal law", "legacy": "Applicable personal law"},
    "procedural": {"current": "CPC 1908 / Family Courts Act 1984", "legacy": "CPC 1908"},
}
GENERAL_REGIME: dict[str, dict[str, str]] = {
    "substantive": {"current": "As applicable to the cause of action", "legacy": "As applicable"},
}

# Patterns no template may produce (format spec §34). These are asserted to the
# model and checked after generation; they are the failure modes that make a
# draft dangerous rather than merely poor.
COMMON_PROHIBITED: tuple[str, ...] = (
    "wrong_court_name",
    "invented_case_number",
    "invented_rule_number",
    "invented_registry_requirement",
    "unsupported_prescribed_form_claim",
    "incorrect_party_designation",
    "obsolete_statutory_reference_without_historical_context",
)


def _t(
    title: str,
    act_hint: str,
    sections: list[str],
    *,
    family: str,
    document_class: str,
    document_type: str,
    variant: str | None = None,
    regime: dict[str, dict[str, str]] | None = None,
    forum: Iterable[str] = (),
    conditional: Iterable[str] = (),
    optional: Iterable[str] = (),
    annexures: Iterable[str] = (),
    prohibited: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a template entry with every key present.

    A builder rather than 34 hand-written dict literals, because the bug this
    module exists to fix was two registries drifting apart. Missing keys cannot
    happen if there is one place that writes them.

    `sections` stays a flat list of MANDATORY section names: `analyzer.py` and
    `build_draft_prompt()` already read it that way, and keeping the shape means
    no reader had to change.
    """
    return {
        "title": title,
        "act_hint": act_hint,
        "sections": sections,
        "conditional_sections": list(conditional),
        "optional_sections": list(optional),
        "prohibited": [*COMMON_PROHIBITED, *prohibited],
        # Stamped from `_PRAYERS` below, which is where the content lives so a
        # reviewing advocate can read all 31 prayer lists in one place. Present
        # and empty here so no reader can hit a missing key, and
        # `registry_check` fails a template that never gets a real list.
        "prayers": (),
        "never_pray": (),
        "annexures": list(annexures),
        "family": family,
        "document_class": document_class,
        "document_type": document_type,
        "variant": variant,
        "legal_regime": regime or GENERAL_REGIME,
        "forum": list(forum),
    }


_CRIMINAL_COURTS = ("magistrate", "sessions", "high_court", "supreme_court")
_APPELLATE_COURTS = ("sessions", "high_court", "supreme_court")
_CIVIL_COURTS = ("district_court", "high_court")
_VAKALATNAMA = "vakalatnama"

# key -> template object
TEMPLATES: dict[str, dict[str, Any]] = {
    # ══ Bail & Bonds ═════════════════════════════════════════════════════
    # Eight separate documents, not one with a different title. The input
    # schema, argument blocks, procedural history and prayer all differ
    # (format spec §10-§12, §22).
    "bail_regular": _t(
        "Regular Bail Application",
        "BNSS 2023 Chapter XXXV, bail and bonds (formerly CrPC Chapter XXXIII); "
        "offences under BNS 2023 or IPC 1860 according to the date of the offence",
        [
            "Court & Case Header", "Applicant / Accused Details", "FIR Details & Offence",
            "Arrest & Custody Chronology", "Stage of Investigation or Trial", "Grounds for Bail",
            "Personal Circumstances & Roots in Community", "Previous Bail Applications",
            "Conditions Offered by the Applicant", "Prayer", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="regular",
        regime=CRIMINAL_REGIME, forum=_CRIMINAL_COURTS,
        conditional=[
            "Supporting Precedents (with principle extracted)", "Charge-Sheet Status",
            "Parity with Co-Accused", "Medical Grounds", "Affidavit",
        ],
        optional=["Prosecution & Complainant Details", "List of Annexures"],
        annexures=["FIR", "arrest memo", "remand order", "custody certificate", "charge-sheet",
                   "previous bail order", _VAKALATNAMA],
    ),
    "bail_anticipatory": _t(
        "Anticipatory Bail Application",
        "Section 482 BNSS 2023 (formerly Section 438 CrPC)",
        [
            "Court & Case Header", "Applicant Details", "Background & FIR / Complaint Details",
            "Apprehension of Arrest — Basis", "Role Attributed to the Applicant",
            "Grounds for Anticipatory Bail", "No Custodial Interrogation Required",
            "Absence of Flight Risk / Tampering Risk", "Previous Applications",
            "Conditions Offered", "Prayer", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="anticipatory",
        regime=CRIMINAL_REGIME, forum=("sessions", "high_court", "supreme_court"),
        conditional=[
            "Supporting Precedents", "Police Notice or Summons Received",
            "Interim Protection Prayer", "Affidavit",
        ],
        optional=["Applicant's Defence on Merits", "List of Annexures"],
        annexures=["FIR or complaint", "police notice", "summons", "relevant correspondence",
                   "previous orders", _VAKALATNAMA],
        # Pre-arrest relief: the applicant is not in custody, so custody
        # chronology must not appear (format spec §10).
        prohibited=("custody_chronology_for_an_unarrested_applicant",),
    ),
    "bail_interim": _t(
        "Interim Bail Application",
        "BNSS 2023 — interim release pending consideration of the substantive bail "
        "application. Confirm the competent forum and the applicable provision",
        [
            "Court & Case Header", "Applicant Details", "FIR / Case Details",
            "Existing Bail Application or Order", "Current Custody Status",
            "Ground for Interim Relief", "Period and Dates Sought",
            "Undertaking to Surrender", "Prayer for Interim Bail", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="interim",
        regime=CRIMINAL_REGIME, forum=_CRIMINAL_COURTS,
        # The reason drives which factual block opens — format spec §11 is
        # explicit that interim bail is not "regular bail with the word interim".
        conditional=[
            "Medical Emergency Particulars", "Family Emergency Particulars",
            "Examination or Education Particulars", "Supporting Precedents", "Affidavit",
        ],
        optional=["List of Annexures"],
        annexures=["medical records", "hospital certificate", "death certificate", "admit card",
                   "existing bail order", _VAKALATNAMA],
    ),
    "bail_default": _t(
        "Default / Statutory Bail Application",
        "BNSS 2023 — statutory bail on failure to complete investigation within the "
        "prescribed period (formerly Section 167(2) CrPC). Confirm the applicable "
        "period and provision against the governing and any special statute",
        [
            "Court & Case Header", "Applicant Details", "FIR Details & Offences",
            "Custody Chronology — Arrest, Remand and Extensions",
            "Statutory Period Applicable to the Offence",
            "Investigation Status and Charge-Sheet Position", "Computation of Custody",
            "Indefeasible Right to Statutory Bail", "Previous Applications",
            "Prayer", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="default",
        regime=CRIMINAL_REGIME, forum=_CRIMINAL_COURTS,
        conditional=["Charge-Sheet Filing Particulars", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["arrest memo", "remand orders", "custody certificate",
                   "charge-sheet or proof of its absence", _VAKALATNAMA],
    ),
    "bail_transit": _t(
        "Transit Anticipatory Bail Application",
        "Section 482 BNSS 2023 (formerly Section 438 CrPC), sought before a court "
        "outside the territorial jurisdiction in which the FIR is registered. "
        "Availability is jurisdiction- and practice-dependent",
        [
            "Court & Case Header", "Applicant Details",
            "FIR Registered in Another State / District", "Apprehension of Arrest",
            "Basis for Approaching This Court", "Territorial Jurisdiction and Its Limits",
            "Duration of Protection Sought", "Grounds", "Conditions Offered",
            "Prayer for Transit Protection", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="transit",
        regime=CRIMINAL_REGIME, forum=("sessions", "high_court"),
        conditional=["Travel Particulars", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["FIR", "police notice", "proof of residence", "travel documents", _VAKALATNAMA],
        prohibited=("custody_chronology_for_an_unarrested_applicant",),
    ),
    "bail_medical": _t(
        "Bail Application on Medical Grounds",
        "BNSS 2023 Chapter XXXV — bail on medical grounds. The applicable provision "
        "depends on the forum and the stage of the proceeding; confirm before filing",
        [
            "Court & Case Header", "Applicant Details", "FIR Details & Offence",
            "Custody Chronology", "Medical Condition and Diagnosis",
            "Treatment Required and Its Unavailability in Custody",
            "Medical Records Relied Upon", "Grounds for Release on Medical Grounds",
            "Conditions Offered", "Prayer", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="medical",
        regime=CRIMINAL_REGIME, forum=_CRIMINAL_COURTS,
        conditional=["Medical Board Report", "Age or Infirmity", "Supporting Precedents", "Affidavit"],
        optional=["Previous Bail Applications", "List of Annexures"],
        annexures=["medical records", "hospital certificate", "medical board report",
                   "jail medical officer report", _VAKALATNAMA],
    ),
    "bail_temporary": _t(
        "Temporary Bail Application",
        "BNSS 2023 — temporary release for a limited and stated purpose. Confirm the "
        "applicable provision and the competent forum",
        [
            "Court & Case Header", "Applicant Details", "FIR / Case Details",
            "Current Custody Status", "Purpose for Which Temporary Release Is Sought",
            "Period Sought — From and To", "Undertaking to Surrender",
            "Conditions Offered", "Prayer", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail", variant="temporary",
        regime=CRIMINAL_REGIME, forum=_CRIMINAL_COURTS,
        conditional=["Supporting Documents for the Stated Purpose", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["proof of the stated occasion", "existing bail order", _VAKALATNAMA],
    ),
    "bail_pending_appeal": _t(
        "Application for Suspension of Sentence and Bail Pending Appeal",
        "BNSS 2023 — suspension of sentence and release on bail pending appeal "
        "(formerly Section 389 CrPC). Confirm the current provision before filing",
        [
            "Appellate Court & Trial Court Header", "Appellant / Convict Details",
            "Conviction and Sentence Awarded", "Appeal Particulars",
            "Period of Sentence Already Undergone", "Grounds for Suspension of Sentence",
            "Arguable Case on Merits", "Absence of Flight Risk", "Conditions Offered",
            "Prayer for Suspension and Bail", "Verification",
        ],
        family="criminal", document_class="application", document_type="bail",
        variant="pending_appeal", regime=CRIMINAL_REGIME, forum=_APPELLATE_COURTS,
        conditional=["Parity with a Co-Convict", "Medical Grounds", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["certified copy of the judgment", "order of sentence",
                   "memorandum of appeal", "custody certificate", _VAKALATNAMA],
        # Post-conviction relief. The prayer is suspension of sentence, never
        # "enlarge the petitioner on regular bail" — the exact substitution the
        # old single-bail-template collapse produced.
        prohibited=("regular_bail_prayer_after_conviction",),
    ),

    # ══ Criminal — other ═════════════════════════════════════════════════
    "quashing_petition": _t(
        "Petition for Quashing of FIR / Proceedings",
        "Section 528 BNSS 2023 (formerly Section 482 CrPC) / Article 226 Constitution of India",
        [
            "Court & Case Header", "Parties", "Jurisdiction", "Background & FIR / Proceedings",
            "Grounds for Quashing", "Prima Facie Case for Quashing",
            "Abuse of Process / No Cognizable Offence Disclosed", "Supporting Precedents",
            "Final Prayer", "Verification",
        ],
        family="criminal", document_class="petition", document_type="quashing", variant="fir",
        regime=CRIMINAL_REGIME, forum=("high_court",),
        conditional=["Interim Stay Prayer", "Settlement or Compromise Between the Parties", "Affidavit"],
        optional=["List of Dates", "List of Annexures"],
        annexures=["FIR", "charge sheet", "impugned proceedings", _VAKALATNAMA],
    ),
    "discharge_application": _t(
        "Application for Discharge",
        "BNSS 2023 — discharge before a Court of Session or a Magistrate "
        "(formerly Sections 227 / 239 CrPC). Confirm the provision for the forum",
        [
            "Court & Case Header", "Accused / Applicant Details",
            "Charge Sheet and Stage of Proceedings", "Grounds for Discharge",
            "Insufficient Material Against the Accused", "No Prima Facie Case",
            "Supporting Precedents", "Prayer for Discharge", "Verification",
        ],
        family="criminal", document_class="application", document_type="discharge", variant=None,
        regime=CRIMINAL_REGIME, forum=("magistrate", "sessions"),
        conditional=["Previous Orders on the Same Prayer", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["charge sheet", "statements relied upon", _VAKALATNAMA],
    ),
    "criminal_complaint": _t(
        "Private Criminal Complaint",
        "BNSS 2023 — complaint to a Magistrate and examination of the complainant "
        "(formerly Sections 190 and 200 CrPC); offences under BNS 2023 or IPC 1860 "
        "according to the date of the offence",
        [
            "Magistrate Court Header", "Complainant Details", "Accused Details", "Jurisdiction",
            "Facts Constituting the Offence (Chronological)",
            "Date, Time and Place of the Offence", "Offences Alleged",
            "Documents Relied Upon", "List of Witnesses",
            "Cause of Action and Limitation", "Prayer", "Verification",
        ],
        family="criminal", document_class="complaint", document_type="private_complaint",
        variant=None, regime=CRIMINAL_REGIME, forum=("magistrate",),
        conditional=[
            "Previous Police Complaint and Its Outcome",
            "Sanction or Other Statutory Prerequisite",
            "Certificate for Electronic Evidence", "Affidavit of the Complainant",
        ],
        optional=["Interim Prayer", "List of Annexures"],
        annexures=["previous police complaint", "acknowledgement of the complaint",
                   "documentary evidence", "list of witnesses", _VAKALATNAMA],
    ),
    "criminal_appeal": _t(
        "Criminal Appeal",
        "BNSS 2023 Chapter XXXII, appeals (formerly CrPC Chapter XXIX). Confirm the "
        "appellate forum and the governing provision",
        [
            "Appellate Court Header", "Appellant & Respondent Details",
            "Trial Court and Case Particulars", "Impugned Judgment and Order of Sentence",
            "Facts of the Prosecution Case", "Findings Challenged", "Grounds of Appeal",
            "Errors of Law", "Errors of Fact and Appreciation of Evidence",
            "Limitation", "Prayer", "Verification",
        ],
        family="criminal", document_class="appeal", document_type="criminal_appeal",
        variant="conviction", regime=CRIMINAL_REGIME, forum=_APPELLATE_COURTS,
        conditional=[
            "Application for Condonation of Delay", "Prayer for Suspension of Sentence",
            "Supporting Precedents", "Affidavit",
        ],
        optional=["List of Dates", "List of Annexures"],
        annexures=["certified copy of the impugned judgment", "order of sentence",
                   "trial court record references", _VAKALATNAMA],
    ),
    "revision_petition_criminal": _t(
        "Criminal Revision Petition",
        "BNSS 2023 — revisional jurisdiction (formerly Sections 397-401 CrPC)",
        [
            "Court & Case Header", "Parties & Original Court Details",
            "Impugned Order / Judgment Details", "Grounds for Revision",
            "Illegality / Irregularity / Impropriety", "Supporting Precedents",
            "Prayer", "Verification",
        ],
        family="criminal", document_class="revision", document_type="criminal_revision",
        variant=None, regime=CRIMINAL_REGIME, forum=("sessions", "high_court"),
        conditional=["Interim Stay Prayer", "Condonation of Delay", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["certified copy of the impugned order", _VAKALATNAMA],
    ),

    # ══ Civil ════════════════════════════════════════════════════════════
    "plaint": _t(
        "Civil Plaint",
        "CPC 1908 — Order VII Rule 1",
        [
            "Court & Case Header", "Parties & Addresses",
            "Jurisdiction (Territorial, Pecuniary, Subject-matter)",
            "Cause of Action — When & Where Arose", "Facts of the Case (Chronological)",
            "Legal Basis & Applicable Provisions", "Valuation & Court Fees",
            "Reliefs Claimed", "List of Documents", "Prayer", "Verification",
        ],
        family="civil", document_class="pleading", document_type="plaint", variant=None,
        regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Interim Relief Prayer", "Limitation and Its Computation",
                     "Statutory Notice Where Required", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["cause of action documents", "court fee", _VAKALATNAMA],
    ),
    "written_statement": _t(
        "Written Statement",
        "CPC 1908 — Order VIII",
        [
            "Court & Case Header", "Defendant / Respondent Details", "Preliminary Objections",
            "Para-wise Reply to Plaint", "Additional Facts in Defence", "Legal Grounds",
            "Supporting Precedents", "Prayer", "Verification",
        ],
        family="civil", document_class="pleading", document_type="written_statement",
        variant=None, regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Set-Off", "Counter-claim", "Condonation of Delay in Filing", "Affidavit"],
        optional=["List of Annexures"],
        annexures=[_VAKALATNAMA],
    ),
    "injunction_application": _t(
        "Application for Injunction (Interim / Permanent)",
        "Order XXXIX Rules 1 & 2 CPC / Sections 37-42 Specific Relief Act 1963",
        [
            "Court & Case Header", "Applicant & Respondent Details", "Background & Facts",
            "Three-Part Test: Prima Facie Case", "Three-Part Test: Irreparable Injury",
            "Three-Part Test: Balance of Convenience", "Applicable Provisions",
            "Supporting Precedents", "Prayer for Injunction", "Verification",
        ],
        family="civil", document_class="application", document_type="injunction", variant=None,
        regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Undertaking as to Damages", "Ex-parte Ad-Interim Prayer and Its Urgency",
                     "Affidavit"],
        optional=["List of Annexures"],
        annexures=["documents establishing the right asserted", _VAKALATNAMA],
    ),
    "appeal_civil": _t(
        "First Appeal / Memorandum of Appeal",
        "Order XLI CPC / Sections 96-99 CPC",
        [
            "Court & Case Header", "Appellant & Respondent Details",
            "Original Decree / Judgment Details", "Grounds of Appeal",
            "Factual Errors in Judgment", "Legal Errors in Judgment",
            "Supporting Precedents", "Prayer", "Verification",
        ],
        family="civil", document_class="appeal", document_type="civil_appeal", variant="first",
        regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Substantial Questions of Law", "Stay of Execution",
                     "Condonation of Delay", "Affidavit"],
        optional=["List of Dates", "List of Annexures"],
        annexures=["certified copy of the decree", "certified copy of the judgment", _VAKALATNAMA],
    ),
    "execution_application": _t(
        "Execution Application",
        "Order XXI CPC",
        [
            "Court & Case Header", "Decree Holder & Judgment Debtor Details",
            "Decree / Award Details", "Grounds for Execution", "Mode of Execution Sought",
            "Prayer", "Verification",
        ],
        family="civil", document_class="application", document_type="execution", variant=None,
        regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Assets / Property Known to the Decree Holder", "Payments Already Received",
                     "Limitation", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["certified copy of the decree", "certified copy of the judgment", _VAKALATNAMA],
    ),
    "counter_claim": _t(
        "Counter-Claim",
        "Order VIII Rule 6A CPC",
        [
            "Court & Case Header", "Counter-Claimant (Defendant) Details",
            "Original Suit Background", "Grounds for Counter-Claim",
            "Counter-Claim Allegations (Para-wise)", "Relief Sought in Counter-Claim",
            "Applicable Provisions", "Prayer", "Verification",
        ],
        family="civil", document_class="pleading", document_type="counter_claim", variant=None,
        regime=CIVIL_REGIME, forum=_CIVIL_COURTS,
        conditional=["Supporting Precedents", "Valuation and Court Fee", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["documents relied upon", "court fee", _VAKALATNAMA],
    ),

    # ══ Constitutional / Writ ════════════════════════════════════════════
    "writ_petition_hc": _t(
        "Writ Petition (High Court — Article 226)",
        "Article 226 Constitution of India",
        [
            "Court & Case Header", "Parties", "Jurisdiction under Article 226",
            "Facts of the Case", "Questions of Law",
            "Grounds — Violation of Fundamental / Legal Rights",
            "Failure of the State / Authority", "Supporting Precedents",
            "Final Prayer", "Verification",
        ],
        family="constitutional", document_class="writ", document_type="writ_petition",
        variant="article_226", regime=GENERAL_REGIME, forum=("high_court",),
        conditional=["Interim Relief Prayer", "Alternative Remedy and Why It Is Inadequate",
                     "Delay and Laches", "Affidavit"],
        optional=["List of Dates", "List of Annexures"],
        annexures=["impugned order", _VAKALATNAMA],
    ),
    "writ_petition_sc": _t(
        "Writ Petition (Supreme Court — Article 32)",
        "Article 32 Constitution of India",
        [
            "Court & Case Header", "Parties", "Jurisdiction under Article 32",
            "Statement of Facts", "Questions of Law",
            "Grounds — Violation of Fundamental Rights",
            "Why High Court Relief is Inadequate / Not Approached",
            "Supporting Precedents", "Final Prayer", "Verification",
        ],
        family="constitutional", document_class="writ", document_type="writ_petition",
        variant="article_32", regime=GENERAL_REGIME, forum=("supreme_court",),
        conditional=["Interim Relief Prayer", "Affidavit", "Advocate-on-Record Particulars"],
        optional=["Synopsis and List of Dates", "List of Annexures"],
        annexures=["impugned order", _VAKALATNAMA],
    ),

    # ══ Notices ══════════════════════════════════════════════════════════
    # A different format class entirely: no cause title, no court heading, no
    # prayer to a court, no verification (format spec §43).
    "legal_notice": _t(
        "Legal Notice",
        "As applicable to the cause of action",
        [
            "Advocate / Sender Details", "Addressee Details", "Subject Line",
            "Instructions of Client", "Background & Facts",
            "Legal Violations / Cause of Action", "Applicable Provisions",
            "Demand / Relief", "Time for Compliance", "Consequence of Non-Compliance", "Closing",
        ],
        family="notice", document_class="notice", document_type="legal_notice", variant=None,
        regime=GENERAL_REGIME, forum=(),
        conditional=["Statutory Notice Period Where Prescribed", "Reservation of Rights"],
        optional=["List of Enclosures"],
        annexures=["documents relied upon"],
        prohibited=("court_cause_title_on_a_notice", "verification_clause_on_a_notice",
                    "prayer_to_a_court_on_a_notice"),
    ),
    "reply_to_legal_notice": _t(
        "Reply to Legal Notice",
        "As applicable to the cause of action",
        [
            "Advocate / Sender Details", "Original Notice Reference",
            "Denial of Allegations (Para-wise)", "Counter-Position of Client",
            "Legal Basis for Denial", "Closing",
        ],
        family="notice", document_class="reply", document_type="notice_reply", variant=None,
        regime=GENERAL_REGIME, forum=(),
        conditional=["Demand / Counter-demand", "Closing Warning", "Reservation of Rights"],
        optional=["List of Enclosures"],
        annexures=["documents relied upon"],
        prohibited=("court_cause_title_on_a_notice", "verification_clause_on_a_notice",
                    "prayer_to_a_court_on_a_notice"),
    ),

    # ══ Family ═══════════════════════════════════════════════════════════
    # Mutual consent and contested are separate documents. Format spec §13:
    # "never generate a contested-divorce template and merely remove the
    # allegations for a mutual-consent matter".
    "divorce_mutual": _t(
        "Petition for Divorce by Mutual Consent",
        "Section 13B Hindu Marriage Act 1955 / Section 28 Special Marriage Act 1954 / "
        "the applicable personal law. Confirm the governing statute from the parties' marriage",
        [
            "Family Court Header", "Petitioner No. 1 Details", "Petitioner No. 2 Details",
            "Date, Place and Form of Marriage", "Jurisdiction", "Period of Separation",
            "Failure of Reconciliation", "Mutual Consent and Free Will",
            "Terms of Settlement", "Prayer", "Verification",
        ],
        family="family", document_class="petition", document_type="divorce", variant="mutual_consent",
        regime=FAMILY_REGIME, forum=("family_court", "district_court"),
        conditional=[
            "Children — Custody, Access and Maintenance",
            "Permanent Alimony or One-Time Settlement", "Property and Stridhan Division",
            "Withdrawal of Pending Proceedings", "Second Motion Particulars",
            "Joint Affidavit of Both Petitioners",
        ],
        optional=["List of Annexures"],
        annexures=["marriage certificate", "proof of identity and address of both parties",
                   "photographs of the marriage", "settlement agreement",
                   "previous court orders", _VAKALATNAMA],
        # A consent petition that levels allegations is not a consent petition.
        prohibited=("allegations_against_either_party_in_a_consent_petition",
                    "contested_ground_pleaded_in_a_mutual_consent_petition"),
    ),
    "divorce_contested": _t(
        "Petition for Divorce (Contested)",
        "Section 13 Hindu Marriage Act 1955 / Section 27 Special Marriage Act 1954 / "
        "the applicable personal law. Confirm the governing statute and the pleaded ground",
        [
            "Family Court Header", "Petitioner Details", "Respondent Details",
            "Date, Place and Form of Marriage", "Jurisdiction",
            "Statutory Ground Relied Upon", "Facts and Incidents Supporting the Ground",
            "Chronology of Events", "Cause of Action", "No Collusion or Connivance",
            "Prayer", "Verification",
        ],
        family="family", document_class="petition", document_type="divorce", variant="contested",
        regime=FAMILY_REGIME, forum=("family_court", "district_court"),
        conditional=[
            "Children — Custody and Maintenance", "Interim Relief",
            "Maintenance and Permanent Alimony", "Property and Stridhan",
            "Pending Proceedings Between the Parties", "Supporting Precedents", "Affidavit",
        ],
        optional=["List of Witnesses", "List of Annexures"],
        annexures=["marriage certificate", "medical records", "police complaints",
                   "correspondence and messages relied upon", "previous court orders", _VAKALATNAMA],
    ),
    "maintenance_application": _t(
        "Application for Maintenance",
        "BNSS 2023 — maintenance of wife, children and parents (formerly Section 125 "
        "CrPC) / Section 24 Hindu Marriage Act 1955 / PWDVA 2005, as applicable",
        [
            "Court & Case Header", "Applicant & Respondent Details", "Relationship & Dependency",
            "Income & Financial Circumstances of Respondent", "Applicant's Needs & Expenses",
            "Grounds for Maintenance", "Final Prayer", "Verification",
        ],
        family="family", document_class="application", document_type="maintenance", variant=None,
        regime=FAMILY_REGIME, forum=("magistrate", "family_court", "district_court"),
        conditional=["Interim Maintenance Prayer", "Children's Expenses",
                     "Existing Maintenance Orders", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["proof of relationship", "income documents of the respondent",
                   "expense records", "existing orders", _VAKALATNAMA],
    ),

    # ══ Property ═════════════════════════════════════════════════════════
    "eviction_petition": _t(
        "Eviction Petition",
        "Transfer of Property Act 1882 / the applicable State Rent Control Act",
        [
            "Court & Case Header", "Landlord (Petitioner) & Tenant (Respondent) Details",
            "Property Description", "Tenancy History & Rent Agreed", "Ground(s) for Eviction",
            "Default / Breach Details", "Applicable Provisions", "Prayer", "Verification",
        ],
        family="property", document_class="petition", document_type="eviction", variant=None,
        regime=CIVIL_REGIME, forum=("district_court", "high_court"),
        conditional=["Statutory Notice to Quit", "Arrears and Their Computation",
                     "Bona Fide Requirement", "Supporting Precedents", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["tenancy agreement", "rent receipts", "notice to quit",
                   "title documents", _VAKALATNAMA],
    ),

    # ══ Commercial ═══════════════════════════════════════════════════════
    # Not a pleading: no court, no prayer, no verification (format spec §44).
    "contract_agreement": _t(
        "Contract / Agreement",
        "Indian Contract Act 1872",
        [
            "Title, Date & Place of Execution", "Parties & Addresses", "Recitals (WHEREAS clauses)",
            "Definitions & Interpretation", "Scope of Work / Subject Matter",
            "Consideration & Payment Terms", "Rights & Obligations of Each Party",
            "Representations & Warranties", "Term, Termination & Amendment",
            "Dispute Resolution (Arbitration / Courts)", "Governing Law & Jurisdiction",
            "Signature Block & Execution",
        ],
        family="commercial", document_class="agreement", document_type="contract", variant=None,
        regime=GENERAL_REGIME, forum=(),
        conditional=["Confidentiality & IP Rights", "Indemnification & Limitation of Liability",
                     "Force Majeure", "Data Protection", "Schedules and Annexures"],
        optional=["Notices Clause", "Severability and General Clauses"],
        annexures=["schedules referred to in the agreement"],
        prohibited=("court_cause_title_on_an_agreement", "verification_clause_on_an_agreement",
                    "prayer_to_a_court_on_an_agreement"),
    ),

    # ══ General ══════════════════════════════════════════════════════════
    "affidavit": _t(
        "Affidavit",
        "Notaries Act 1952 / Oaths Act 1969",
        [
            "Court / Authority Header", "Deponent Details", "Solemn Affirmation",
            "Numbered Statement of Facts", "Verification Clause", "Notary / Commissioner Block",
        ],
        family="general", document_class="affidavit", document_type="affidavit", variant=None,
        regime=GENERAL_REGIME, forum=(),
        conditional=["Reference to the Proceeding It Supports", "Exhibits Referred To"],
        optional=["List of Annexures"],
        annexures=["documents referred to in the affidavit"],
    ),
    "consumer_complaint": _t(
        "Consumer Complaint",
        "Consumer Protection Act 2019",
        [
            "Forum / Commission Header", "Complainant & Opposite Party Details",
            "Jurisdiction (Pecuniary & Territorial)", "Facts of the Case",
            "Deficiency in Service / Unfair Trade Practice", "Loss / Damage Suffered",
            "Applicable Provisions (CPA 2019)",
            "Reliefs Sought (Refund / Compensation / Penalty)", "List of Documents",
            "Prayer", "Verification",
        ],
        family="consumer", document_class="complaint", document_type="consumer_complaint",
        variant=None, regime=GENERAL_REGIME, forum=("consumer_commission",),
        conditional=["Limitation and Condonation", "Interim Relief", "Affidavit"],
        optional=["List of Annexures"],
        annexures=["purchase invoice", "correspondence", "warranty documents"],
    ),
    "research_memo": _t(
        "Legal Research Memo",
        "General — no specific act",
        [
            "Header (To / From / Re / Date)", "Question(s) Presented", "Brief Answer",
            "Statement of Facts", "Discussion & Analysis", "Supporting Authorities",
            "Conclusion & Recommendation",
        ],
        family="general", document_class="memorandum", document_type="research_memo",
        variant=None, regime=GENERAL_REGIME, forum=(),
        conditional=["Contrary Authority and Its Treatment", "Open Questions"],
        optional=["Appendix"],
        annexures=[],
        prohibited=("court_cause_title_on_a_memorandum", "prayer_to_a_court_on_a_memorandum"),
    ),
}


# ---------------------------------------------------------------------------
# Aliases
# ---------------------------------------------------------------------------
#
# The first block is the compatibility layer: these were the registry's own keys
# before it was re-keyed to the frontend catalogue. `workspace_artifacts` still
# holds rows stamped with them (bail_application x4), and `/drafting/analyze`
# resolves a draft_type from `artifact_type`, so removing them would break the
# insight panel for every existing draft.
#
# `divorce_petition` maps to the CONTESTED petition deliberately: a bare
# "divorce petition" with no consent recorded is the contested form, and mapping
# it to mutual consent would fabricate an agreement between the parties.
# ---------------------------------------------------------------------------
# What each document may ask for
# ---------------------------------------------------------------------------
#
# ⛔ READ THIS BEFORE EDITING A PRAYER. An advocate read one draft of all 28
# document types on 23 December 2026 and found prayers that *harm the client*:
#
#   default bail        asked the court to direct the police to complete the
#                       investigation and file the charge-sheet -- the very
#                       omission the application exists to rely on
#   criminal appeal     for an accused appellant, asked for further
#                       investigation, forensic testing of the weapon and a
#                       fresh FIR, all of which strengthen the case against him
#   anticipatory bail   asked that the police "shall not proceed with any
#                       further investigation", which courts very rarely order
#                       and which weakens the application for being asked
#   temporary bail      undertook not to leave the court's jurisdiction, where
#                       the bail was sought to attend a wedding in Nashik
#   eviction            pleaded that the lease "has not been terminated" and
#                       that the tenant had not breached it -- the tenant's case
#
# The model did not misunderstand the law. It was asked for a prayer clause and
# nothing told it which prayers belong to this document, so it wrote the ones
# that read like a prayer clause. `may` is therefore a CLOSED list, and `never`
# names the specific wrong turns above so they cannot come back.
#
# ⚠️ These lists are legal content and are the advocate's to confirm. Each is
# ordinary Indian practice for the document, but "ordinary" is not "settled for
# your forum" -- a prayer that a particular court expects differently belongs
# here, not in a prompt.
#
# ⛔ FOUR DOCUMENTS HAVE NO PRAYER AT ALL. A legal notice, a reply to one, an
# affidavit and a research memo are not addressed to a court, and all four used
# to end by praying to "this Hon'ble Court" -- the reply asking a court to make
# the other side withdraw its letter. An empty `may` with a stated reason is how
# that is said, and `_section_plan` renders it as a prohibition.
_PRAYERS: dict[str, dict[str, tuple[str, ...]]] = {
    "bail_regular": {
        "may": (
            "release the applicant on bail during the investigation or trial, on such terms and conditions as this Hon'ble Court deems fit",
            "release the applicant on furnishing a personal bond of Rs [AMOUNT] with [NUMBER] surety or sureties of the like amount",
            "grant interim bail pending the disposal of this application",
        ),
        "never": (
            "any direction to the investigating agency about how or when to conduct, complete or close the investigation",
            "any relief touching guilt or innocence, which is for the trial and not for a bail application",
        ),
    },
    "bail_anticipatory": {
        "may": (
            "direct that in the event of arrest in connection with FIR No. [FIR NUMBER], the applicant be released on bail on such terms as this Hon'ble Court deems fit",
            "grant interim protection from arrest pending the disposal of this application",
            "direct the applicant to join and co-operate with the investigation as and when required",
        ),
        "never": (
            "any prayer restraining the police from investigating or from proceeding with the investigation -- it is very rarely granted and asking for it weakens the application",
            "quashing of the FIR or the proceedings, which is a separate petition on separate grounds",
        ),
    },
    "bail_interim": {
        "may": (
            "release the applicant on interim bail pending the disposal of the substantive bail application",
            "release the applicant on interim bail for [NUMBER] days on the ground of [GROUND]",
            "direct the applicant to surrender on the expiry of the interim period",
        ),
        "never": (
            "final or regular bail, which is the relief claimed in the substantive application and not here",
            "any direction to the investigating agency about the conduct of the investigation",
        ),
    },
    "bail_default": {
        "may": (
            "release the applicant on statutory bail, the indefeasible right having accrued on the failure to complete the investigation within the period prescribed",
            "release the applicant on furnishing a personal bond of Rs [AMOUNT] with [NUMBER] surety or sureties, the applicant being prepared to furnish the same",
            "direct the release of the applicant forthwith",
        ),
        # The one that matters most in this file.
        "never": (
            "NEVER: any direction to the investigating agency to complete the investigation, to file the charge-sheet or final report, or to produce a pending report of any kind -- the incomplete investigation IS the ground of this application, and asking the court to cure it asks the court to destroy the right being claimed",
            "any prayer for an extension of time to the prosecution for any purpose",
        ),
    },
    "bail_transit": {
        "may": (
            "grant transit anticipatory bail for [NUMBER] days to enable the applicant to approach the competent court at [PLACE]",
            "direct that in the event of arrest within that period the applicant be released on bail",
        ),
        "never": (
            "substantive anticipatory bail beyond the transit period, which is for the competent court to consider",
            "any relief on the merits of the FIR or the allegations",
        ),
    },
    "bail_medical": {
        "may": (
            "release the applicant on bail on medical grounds for the treatment of [CONDITION]",
            "direct the jail authorities to shift the applicant to [HOSPITAL] for treatment, and to produce a report of the applicant's condition",
            "release the applicant on bail for [NUMBER] days to undergo [PROCEDURE], with a direction to surrender thereafter",
        ),
        "never": (
            "any direction to the investigating agency about the conduct of the investigation",
        ),
    },
    "bail_temporary": {
        "may": (
            "release the applicant on temporary bail from [START DATE] to [END DATE] for the purpose of [PURPOSE]",
            "permit the applicant to travel to [PLACE] for that purpose and to report to [POLICE STATION] on arrival and departure",
            "direct the applicant to surrender before this Hon'ble Court on [SURRENDER DATE]",
        ),
        "never": (
            "NEVER: any undertaking or condition inconsistent with the purpose for which the bail is sought -- an undertaking not to leave the jurisdiction contradicts a prayer to travel outside it, and a draft that says both says nothing",
            "any relief extending beyond the dates applied for",
        ),
    },
    "bail_pending_appeal": {
        "may": (
            "suspend the execution of the sentence dated [DATE] pending the disposal of the appeal",
            "release the appellant on bail pending the disposal of the appeal, on such terms as this Hon'ble Court deems fit",
            "stay the recovery of the fine imposed pending the disposal of the appeal",
        ),
        "never": (
            "setting aside the conviction or the sentence, which is the relief in the appeal itself and not in this application",
        ),
    },
    "quashing_petition": {
        "may": (
            "quash FIR No. [FIR NUMBER] registered at [POLICE STATION] and all proceedings arising therefrom",
            "stay further proceedings in [CASE NUMBER] pending the disposal of this petition",
            "direct that no coercive steps be taken against the petitioner pending the disposal of this petition",
        ),
        "never": (
            "further investigation, re-investigation or any direction to investigate -- the petition asks for the proceedings to end, not to continue",
            "any finding of guilt or innocence on the merits",
        ),
    },
    "discharge_application": {
        "may": (
            "discharge the accused in [CASE NUMBER] for want of sufficient ground to proceed",
            "drop the charge under [SECTION] as disclosed by the material on record",
        ),
        "never": (
            "acquittal, which is a verdict after trial and not available at the stage of charge",
            "further investigation or the summoning of additional material for the prosecution",
        ),
    },
    "criminal_complaint": {
        "may": (
            "take cognizance of the offences under [SECTIONS] disclosed by this complaint",
            "examine the complainant and the witnesses on oath",
            "issue process or summons to the accused",
            "direct an investigation into the allegations by [POLICE STATION] and call for a report",
        ),
        "never": (
            "conviction or sentence, which can follow only a trial",
        ),
    },
    "criminal_appeal": {
        "may": (
            "set aside the conviction and sentence dated [DATE] and acquit the appellant of the charges",
            "in the alternative, reduce the sentence to the period already undergone",
            "suspend the sentence and release the appellant on bail pending the disposal of this appeal",
            "set aside the conviction and remand the matter for retrial in accordance with law",
        ),
        "never": (
            "NEVER: further investigation, a fresh FIR, or the forensic testing or re-testing of any article -- each of these is a prosecution relief, and an accused appellant who asks for them asks for the case against him to be strengthened",
            "any direction that would reopen or supplement the prosecution evidence",
        ),
    },
    "revision_petition_criminal": {
        "may": (
            "set aside the impugned order dated [DATE] passed by [COURT] in [CASE NUMBER]",
            "modify the impugned order to the extent of [EXTENT]",
            "stay the operation of the impugned order pending the disposal of this petition",
        ),
        "never": (
            "relief available only in appeal, such as a re-appreciation of the evidence as a matter of right",
            "further investigation or any direction strengthening the prosecution",
        ),
    },
    "plaint": {
        "may": (
            "pass a decree for [RELIEF] in favour of the plaintiff and against the defendant",
            "pass a decree for a sum of Rs [AMOUNT] together with interest at [RATE] per cent per annum from [DATE] till realisation",
            "pass a decree of permanent injunction restraining the defendant from [ACT]",
            "pass a decree for possession of the suit property described in the schedule",
            "award the costs of the suit to the plaintiff",
        ),
        "never": (),
    },
    "written_statement": {
        "may": (
            "dismiss the suit with costs",
            "dismiss the suit as barred by [BAR] and award costs to the defendant",
        ),
        "never": (
            "NEVER: any affirmative relief for the defendant -- a written statement defends; relief for the defendant requires a counter-claim or a set-off, which is a separate pleading",
            "NEVER: any statement conceding the plaintiff's case or attributing the defendant's own acts to the plaintiff",
        ),
    },
    "injunction_application": {
        "may": (
            "restrain the defendant, their agents and servants from [ACT] till the disposal of the suit",
            "grant an ad-interim ex parte injunction in the above terms pending notice to the defendant",
            "appoint a Court Commissioner to visit and report on [SUBJECT]",
            "direct the defendant to maintain status quo in respect of the suit property till the disposal of the suit",
        ),
        "never": (
            "final relief claimed in the suit itself, which an interim application cannot grant",
        ),
    },
    "appeal_civil": {
        "may": (
            "set aside the judgment and decree dated [DATE] passed by [COURT] in [CASE NUMBER]",
            "decree the suit of the appellant as prayed for",
            "in the alternative, remand the matter to the trial court for fresh consideration in accordance with law",
            "stay the execution of the impugned decree pending the disposal of this appeal",
        ),
        "never": (),
    },
    "execution_application": {
        "may": (
            "execute the decree dated [DATE] passed in [CASE NUMBER] by [MODE OF EXECUTION]",
            "attach and sell the property of the judgment-debtor described in the schedule, and pay the proceeds to the decree-holder",
            "issue a warrant of possession in respect of the decree-holder's property",
            "direct the judgment-debtor to deposit the decretal amount of Rs [AMOUNT] together with interest and costs",
            "order the arrest and detention of the judgment-debtor in civil prison",
        ),
        "never": (
            "any relief altering, reopening or going behind the decree under execution",
        ),
    },
    "counter_claim": {
        "may": (
            "pass a decree on the counter-claim for [RELIEF] in favour of the defendant and against the plaintiff",
            "pass a decree for a sum of Rs [AMOUNT] by way of set-off against the plaintiff's claim",
            "dismiss the plaintiff's suit with costs",
        ),
        "never": (),
    },
    "writ_petition_hc": {
        "may": (
            "issue a writ of [WRIT], order or direction quashing the impugned [ORDER OR NOTIFICATION] dated [DATE]",
            "issue a writ of mandamus directing the respondents to [ACT] within such time as this Hon'ble Court may fix",
            "declare [PROVISION OR ACTION] to be ultra vires and void",
            "stay the operation of the impugned order pending the disposal of this petition",
        ),
        "never": (
            "any relief requiring the trial of a disputed question of fact, which the writ jurisdiction does not undertake",
        ),
    },
    "writ_petition_sc": {
        "may": (
            "issue a writ of [WRIT], order or direction for the enforcement of the petitioner's fundamental rights under Article [ARTICLE]",
            "quash the impugned [ORDER OR NOTIFICATION] dated [DATE]",
            "issue a writ of mandamus directing the respondents to [ACT]",
            "stay the operation of the impugned order pending the disposal of this petition",
        ),
        "never": (
            "NEVER: any averment that every alternative remedy has been exhausted where the petition does not also state what was done in the High Court -- a petition that claims exhaustion and in the same breath says the High Court was not approached contradicts itself on the one point that decides maintainability",
        ),
    },
    # ── The four that address nobody but the other side ──────────────────
    "legal_notice": {
        "may": (),
        "never": (
            "NEVER: EVERY prayer. A legal notice is addressed to the recipient, not to a court, and has no prayer clause. It CALLS UPON the recipient to [ACT] within [NUMBER] days, and states that on their failure to do so the client will be constrained to initiate appropriate proceedings at the recipient's risk as to cost and consequence. Never write \"this Hon'ble Court may be pleased to\" or any relief a court grants.",
        ),
    },
    "reply_to_legal_notice": {
        "may": (),
        "never": (
            "NEVER: EVERY prayer. A reply is addressed to the sender's advocate, not to a court. It denies the allegations, states why the claim is not maintainable, and may call upon the sender to withdraw the notice. Never ask a court to make the other side withdraw its letter, and never write \"this Hon'ble Court may be pleased to\".",
        ),
    },
    "affidavit": {
        "may": (),
        "never": (
            "NEVER: EVERY prayer. An affidavit deposes; it does not pray. It ends with the verification and the deponent's signature, and nothing else. Never write \"this Hon'ble Court may be pleased to\".",
        ),
    },
    "research_memo": {
        "may": (),
        "never": (
            "NEVER: EVERY prayer. A research memo advises the instructing advocate. It is not addressed to a court, it asks for nothing, and it ends with its conclusion. Never write a prayer clause or \"this Hon'ble Court may be pleased to\".",
        ),
    },
    "contract_agreement": {
        "may": (),
        "never": (
            "NEVER: EVERY prayer. An agreement records what the parties undertake to each other. It has no prayer clause, no court and no relief -- it ends with the execution and attestation clauses. Never write \"this Hon'ble Court may be pleased to\".",
        ),
    },
    # ── Family, tenancy, consumer ────────────────────────────────────────
    "divorce_mutual": {
        "may": (
            "dissolve the marriage between the parties solemnised on [DATE] by a decree of divorce by mutual consent",
            "record the terms of settlement set out above as binding between the parties",
            "waive or reduce the statutory waiting period, the parties having already lived separately since [DATE] and all disputes having been settled",
        ),
        "never": (
            "any contested relief, such as a finding of cruelty or desertion against either party -- a mutual consent petition alleges no fault",
            "maintenance as a contested claim, the settlement being recorded by consent",
        ),
    },
    "divorce_contested": {
        "may": (
            "dissolve the marriage between the parties solemnised on [DATE] by a decree of divorce on the ground of [GROUND]",
            "grant permanent alimony and maintenance of Rs [AMOUNT] to the petitioner",
            "grant the custody of the minor child or children to the petitioner, with such visitation to the respondent as this Hon'ble Court deems fit",
            "award the costs of the petition to the petitioner",
        ),
        "never": (
            "NEVER: any relief in favour of the respondent -- custody to the respondent, or maintenance payable BY the petitioner TO the respondent. The petition is pleaded for the client, and a prayer that reverses the sides reverses the case",
        ),
    },
    "maintenance_application": {
        "may": (
            "direct the respondent to pay maintenance of Rs [AMOUNT] per month to the applicant from [DATE]",
            "direct the respondent to pay interim maintenance pending the disposal of this application",
            "direct the respondent to pay the litigation expenses of Rs [AMOUNT]",
            "direct that the maintenance be paid by [MODE] by the [DAY] day of each month",
        ),
        "never": (
            "NEVER: any direction that the APPLICANT pay anything to the respondent -- the applicant is the one claiming maintenance",
        ),
    },
    "eviction_petition": {
        "may": (
            "pass a decree or order of eviction against the respondent in respect of the tenanted premises on the ground of [GROUND]",
            "direct the respondent to pay arrears of rent of Rs [AMOUNT] for the period [PERIOD]",
            "direct the respondent to pay mesne profits or damages for use and occupation at Rs [AMOUNT] per month from [DATE] till possession is handed over",
            "award the costs of the petition to the petitioner",
        ),
        "never": (
            "NEVER: any averment or prayer proceeding on the footing that the tenancy subsists, that it has not been terminated, or that the respondent has committed no breach -- that is the tenant's case, and pleading it concedes the petition",
        ),
    },
    "consumer_complaint": {
        "may": (
            "direct the opposite party to refund Rs [AMOUNT] together with interest at [RATE] per cent per annum from [DATE]",
            "direct the opposite party to replace the goods, or to repair the defect, free of cost",
            "award compensation of Rs [AMOUNT] for the deficiency in service and the consequent mental agony and harassment",
            "award the costs of this complaint to the complainant",
        ),
        "never": (
            "any criminal relief, such as prosecution, arrest or a direction to register an FIR -- a consumer forum grants none of these",
        ),
    },
}


def prayer_plan(template_key: str) -> str:
    """The prayer block for the prompt: what may be asked, and what may not.

    Both halves are needed. The closed list alone leaves a model free to add one
    more that "sounds like a prayer", which is how a default bail application
    came to ask for the charge-sheet it exists to say is missing.
    """
    spec = _PRAYERS.get(template_key)
    if not spec:
        return ""
    blocks: list[str] = []
    may = spec.get("may", ())
    if may:
        blocks.append(
            "PERMITTED PRAYERS -- the prayer clause may ask for these and NOTHING else.\n"
            "Choose the ones the supplied facts support, fill in the square brackets from\n"
            "those facts, and drop the rest. Do not add a prayer of your own invention:\n"
            + "\n".join(f"  - {p}" for p in may)
        )
    else:
        blocks.append("THIS DOCUMENT HAS NO PRAYER CLAUSE.")
    never = spec.get("never", ())
    if never:
        blocks.append(
            "MUST NOT BE ASKED FOR IN THIS DOCUMENT -- each of these damages the client's\n"
            "own case, and each has actually appeared in a draft of this type:\n"
            + "\n".join(f"  - {p}" for p in never)
        )
    return "\n\n".join(blocks)


# Stamped onto the templates so every entry carries the keys and nothing can
# read a template that has no prayer rules. `registry_check` asserts coverage.
for _key, _spec in _PRAYERS.items():
    TEMPLATES[_key]["prayers"] = _spec.get("may", ())
    TEMPLATES[_key]["never_pray"] = _spec.get("never", ())


LEGACY_KEYS: dict[str, str] = {
    "bail_application": "bail_regular",
    "anticipatory_bail": "bail_anticipatory",
    "divorce_petition": "divorce_contested",
}

# Templates the backend keeps that the frontend catalogue does not offer a card
# for. Listed explicitly so `contract-check.mjs` can tell "deliberately
# backend-only" from "someone added a template and forgot the card" — the
# second is the drift that made every Drafting Studio card grey.
#
# These three were in the pre-catalogue registry and still serve free-text
# callers of `/drafting/generate` and `/drafting/templates`. Give any of them a
# card and it should be deleted from this set.
BACKEND_ONLY_TEMPLATES: frozenset[str] = frozenset({
    "revision_petition_criminal",
    "counter_claim",
    "contract_agreement",
})

ALIASES: dict[str, str] = {
    **LEGACY_KEYS,
    # Free-text conveniences for callers that are not the Drafting Studio.
    "bail": "bail_regular", "regular_bail": "bail_regular",
    "anticipatory": "bail_anticipatory", "ab": "bail_anticipatory",
    "interim_bail": "bail_interim", "default_bail": "bail_default",
    "statutory_bail": "bail_default", "transit_bail": "bail_transit",
    "medical_bail": "bail_medical", "temporary_bail": "bail_temporary",
    "suspension_of_sentence": "bail_pending_appeal",
    "quashing": "quashing_petition", "fir_quashing": "quashing_petition",
    "discharge": "discharge_application",
    "private_complaint": "criminal_complaint", "complaint": "criminal_complaint",
    "revision": "revision_petition_criminal",
    "suit": "plaint", "written": "written_statement", "ws": "written_statement",
    "injunction": "injunction_application",
    "appeal": "appeal_civil", "first_appeal": "appeal_civil",
    "execution": "execution_application", "counter": "counter_claim",
    "writ": "writ_petition_hc", "article226": "writ_petition_hc",
    "article32": "writ_petition_sc", "sc": "writ_petition_sc",
    "notice": "legal_notice", "legal": "legal_notice", "reply": "reply_to_legal_notice",
    "divorce": "divorce_contested", "mutual_divorce": "divorce_mutual",
    "maintenance": "maintenance_application", "alimony": "maintenance_application",
    "eviction": "eviction_petition", "tenant": "eviction_petition",
    "contract": "contract_agreement", "agreement": "contract_agreement",
    "memo": "research_memo",
}


TONE_INSTRUCTIONS: dict[str, str] = {
    "formal": (
        "Maintain the measured, precise register of a Senior Advocate filing before the Supreme Court. "
        "Use passive constructions where appropriate: 'It is respectfully submitted', 'It is humbly prayed'. "
        "Every factual assertion must be attributed ('The petitioner submits that...'). "
        "Avoid contractions, colloquialisms, and personal opinions. "
        "Use 'this Hon'ble Court' and 'the learned counsel for the respondent' throughout."
    ),
    "persuasive": (
        "Argue to convince rather than to assert. Lead each submission with the proposition, "
        "then the authority, then the application to these facts. "
        "Acknowledge the opposing contention before answering it, so the answer lands. "
        "Prefer 'it is respectfully submitted that' over bare assertion, and let the "
        "reasoning carry the weight rather than adjectives. Court-level professionalism throughout."
    ),
    "aggressive": (
        "Adopt the uncompromising posture of an advocate pressing a strong case. "
        "Emphasise breaches, violations, and consequences in clear terms. "
        "Use phrases like 'glaring violation', 'wilful disregard', 'irreparable prejudice', "
        "'blatant abuse of process', 'manifest illegality'. "
        "Stress urgency at every turn. Still maintain court-level professionalism — "
        "aggressive in argument, never discourteous."
    ),
    "concise": (
        "Draft in the compressed style of a well-crafted interlocutory application. "
        "Every sentence must carry weight. No ornamental language. "
        "Each paragraph: one legal point, maximum four lines. "
        "Sub-points in numbered lists, not prose. "
        "Omit recitals unless essential. Begin each section with the conclusion, then the reasoning."
    ),
    "consumer_friendly": (
        "Draft so that a lay client reading the document can follow the argument. "
        "Avoid Latin maxims without explanation. Define legal terms the first time they appear. "
        "Maintain full formality in headings and prayer but use plain English in fact paragraphs."
    ),
}

LANGUAGE_PROMPTS: dict[str, str] = {
    "english": "",
    "hindi": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal legal Hindi (Devanagari script). Use standard legal Hindi terminology (न्यायालय, याचिकाकर्ता, प्रतिवादी, आवेदन, etc.). Maintain all case citations in English.",
    "kannada": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal Kannada (Kannada script). Use Karnataka High Court standard Kannada legal terminology. Maintain all case citations in English.",
    "marathi": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal Marathi (Devanagari script). Use Maharashtra court-standard Marathi legal terminology. Maintain all case citations in English.",
    "tamil": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal Tamil (Tamil script). Use Madras High Court standard Tamil legal terminology. Maintain all case citations in English.",
    "telugu": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal Telugu (Telugu script). Use Andhra Pradesh / Telangana High Court standard legal terminology. Maintain all case citations in English.",
    "bengali": "\n\nLANGUAGE INSTRUCTION: Translate the entire document into formal Bengali (Bengali script). Use Calcutta High Court standard legal terminology. Maintain all case citations in English.",
}

# ⚠️ These are drafting *hints*, not a format specification. The authoritative
# presentation and filing rules live in `format_spec.py`, which is honest about
# having no verified court-specific profile yet. Do not grow this dict into a
# format registry — see format spec §5 (content and format are separate layers).
JURISDICTION_RULES: dict[str, str] = {
    "pan_india": (
        "No state-specific practice rule applies. Follow the general procedure under the "
        "governing central legislation and the practice of the court named in the draft."
    ),
    "maharashtra": "Follow Bombay High Court Original Side / Appellate Side Rules as applicable. Refer to Bombay Civil Manual. Stamp duty under Maharashtra Stamp Act 2017.",
    "delhi": "Follow Delhi High Court (Original Side) Rules 2018. Refer to Delhi Courts Practice Directions. Include District Court Establishment details where relevant.",
    "karnataka": "Follow Karnataka High Court Rules. Cite under Karnataka Civil Rules of Practice 1967 where applicable.",
    "tamil_nadu": "Follow Madras High Court Original Side Rules 1956 / Appellate Side Rules. Reference Tamil Nadu Court Fees and Suits Valuation Act 1955.",
    "uttar_pradesh": "Follow Allahabad High Court Rules 1952. Use proper Allahabad HC formatting with Roman/English cause-title conventions.",
    "west_bengal": "Follow Calcutta High Court (Original Side) Rules 1914 / Appellate Side Rules. Reference Bengal, Agra and Assam Civil Courts Act 1887 where relevant.",
    "rajasthan": "Follow Rajasthan High Court Rules 1952. Reference Rajasthan Stamp Act.",
    "gujarat": "Follow Gujarat High Court Rules. Reference Bombay Stamp Act (as applicable in Gujarat).",
    "madhya_pradesh": "Follow Madhya Pradesh High Court Rules. Reference MP Stamp Act.",
    "andhra_pradesh": "Follow Andhra Pradesh High Court Rules. Reference AP Courts Act 1964.",
    "telangana": "Follow Telangana High Court Rules. Reference Telangana Courts Act.",
    "kerala": "Follow Kerala High Court Act 1958 and Rules. Reference Kerala Court Fees and Suits Valuation Act.",
    "punjab_haryana": "Follow Punjab and Haryana High Court Rules and Orders. Reference Punjab Courts Act 1918.",
    "supreme_court": "Follow Supreme Court Rules 2013. Reference the Constitution, Civil Procedure Code, and Supreme Court Practice & Procedure. Use SLP (Civil) / SLP (Criminal) format where applicable.",
}

BNS_NOTE = """
IMPORTANT -- NEW CRIMINAL CODES (effective 1 July 2024):
- Bharatiya Nyaya Sanhita (BNS) 2023 replaces Indian Penal Code 1860.
- Bharatiya Nagarik Suraksha Sanhita (BNSS) 2023 replaces Code of Criminal Procedure 1973.
- Bharatiya Sakshya Adhiniyam (BSA) 2023 replaces Indian Evidence Act 1872.
- For offences committed ON OR AFTER 1 July 2024: cite BNS/BNSS/BSA sections.
- For offences committed BEFORE 1 July 2024: cite IPC/CrPC/Evidence Act.
- Always cross-reference both codes in transitional cases (e.g., "Section 318(4) BNS [erstwhile Section 420 IPC]").
"""

# Derived, not hand-maintained: a criminal template added above is criminal here
# too, without a second list to forget to update.
CRIMINAL_TEMPLATE_KEYS = {k for k, t in TEMPLATES.items() if t["family"] == "criminal"}

_FORMATTING_RULES_BODY = """
FORMATTING RULES FOR INDIAN COURTS (NON-NEGOTIABLE):

1. DOCUMENT HEADER
{header_rules}
   - Parties block: centred, with "...PETITIONER" and "...RESPONDENT" on separate lines
   - Horizontal rule separating header from body

2. SECTION HEADINGS
   - Bold, UPPERCASE, with ordinal number: "1. FACTS OF THE CASE"
   - Sub-sections: "1.1", "1.2" etc.

3. PARAGRAPH NUMBERING
   - Every substantive paragraph gets a number
   - No bullet points in the body -- only numbered paragraphs or sub-paragraphs
   - Each paragraph: 4-6 lines maximum

4. LEGAL REFERENCES
   - Full name on first mention, short form thereafter, following this PATTERN:
     "Section [N] of the [Full Name of the Act], [Year] (hereinafter '[ABBREVIATION]')".
     This is a formatting pattern only. Do NOT reproduce any section number from it --
     cite the provision that actually governs the document you are drafting.
   - Case citations follow the shape "[Case Name] ([Year]) [Volume] [Reporter] [Page]".
     This is a shape only, and it is deliberately given with no real case in it.
     Do NOT cite any judgment that is not supplied to you above.
   - For every case cited: state the HOLDING or PRINCIPLE in 1-2 sentences, not just the name

5. FORMAL LANGUAGE
   - "It is most respectfully submitted that..."
   - "This Hon'ble Court may be pleased to..."
   - "It is humbly prayed that..."
   - Never "please", never "kindly"
   - The second and third of these address a COURT. A document addressed to the
     other side or to the instructing advocate -- a legal notice, a reply to one,
     an agreement, a research memo -- must use neither. See the prayer rules.

6. PRAYER CLAUSE
   - Start: "WHEREFORE, IT IS MOST RESPECTFULLY PRAYED THAT THIS HON'BLE COURT MAY BE PLEASED TO:"
   - Numbered prayer items: (i), (ii), (iii)...
   - End: "AND FOR SUCH OTHER AND FURTHER RELIEF(S) AS THIS HON'BLE COURT MAY DEEM FIT AND PROPER IN THE FACTS AND CIRCUMSTANCES OF THE CASE."
   - Final line: "AND AS IN DUTY BOUND, THE PETITIONER SHALL EVER PRAY."

7. VERIFICATION CLAUSE
{verification_rule}
   - Signed at [PLACE] on [DATE]

8. SIGNATURE BLOCK -- right-aligned, place/date, advocate name, "Advocate for the Petitioner", enrolment number.

9. PLACEHOLDERS -- use [SQUARE_BRACKET_PLACEHOLDERS] for every value not provided (e.g. [CASE_NO], [DATE_OF_ARREST], [AGE], [ADDRESS]). Do NOT explain placeholders in the text.

10. DO NOT INCLUDE any preamble, "Here is the draft..." commentary, AI disclaimers, or anything after the signature block.
"""


def formatting_rules(court: str | None = None, document_title: str | None = None,
                     *, verification_supplied: bool = False) -> str:
    """The formatting rules, with the header example drawn from this matter.

    ⚠️ The header example used to be hardcoded as a **High Court bail
    application** — literally `"IN THE HIGH COURT OF [STATE] AT [CITY]"` and
    `"BAIL APPLICATION NO. [CASE_NO] OF [YEAR]"` — and was sent with every one of
    the thirty-one document types. Live generation showed the model doing the
    obvious thing with it: a private criminal complaint for a Magistrate came
    back headed "IN THE HIGH COURT OF MAHARASHTRA AT PUNE / BAIL APPLICATION
    NO.", which is the wrong forum and the wrong document in the first two
    lines. Format spec §8 forbids exactly this ("never hard-code one universal
    'Indian legal document' format"), and §72 is the reason: one document has
    many court formats.

    So the example is now built from the court and document actually asked for,
    and falls back to neutral placeholders when neither is known — never to a
    worked example of some other document.

    ⚠️ `verification_supplied` is the same lesson a second time. When the form
    carries the client's particulars, `drafting/particulars.py` builds the real
    verification and the prompt hands it over finished — and this rule's own
    `[NAME] / [FATHER'S NAME] / [AGE]` specimen then arrived directly beneath it,
    so the model was given two clauses and an invitation to fill the blanks in
    the second. A worked example being copied is exactly the bug above.
    """
    if court:
        court_rule = (
            f'   - Court name in FULL CAPS, centred, naming THIS court and no other:\n'
            f'     "{court.upper()}"\n'
            f"   - Do not substitute a different court. This document is being prepared for "
            f"the court named above."
        )
    else:
        court_rule = (
            '   - Court name in FULL CAPS, centred, in the form "IN THE [COURT] AT [PLACE]".\n'
            "   - No court was supplied. Use a [COURT NAME] placeholder rather than choosing one."
        )

    if document_title:
        number_rule = (
            f'   - Case number line, naming THIS document:\n'
            f'     "{document_title.upper()} NO. [CASE_NO] OF [YEAR]"'
        )
    else:
        number_rule = (
            '   - Case number line in the form "[DOCUMENT TITLE] NO. [CASE_NO] OF [YEAR]", '
            "using the title of the document you are drafting."
        )

    if verification_supplied:
        verification_rule = (
            "   - The verification clause has already been drawn up for you from the form,\n"
            "     above, with a placeholder for every particular nobody supplied. Reproduce\n"
            "     it exactly. No specimen is given here, because a specimen is a thing to\n"
            "     fill in and these blanks are the answer."
        )
    else:
        verification_rule = (
            '   - "VERIFICATION: I, [NAME], [son/daughter] of [FATHER\'S NAME], aged [AGE] '
            "years, resident of [ADDRESS], do hereby solemnly verify that the contents of "
            "paragraphs [X] to [Y] above are true and correct to my personal knowledge, and "
            'that nothing material has been concealed therefrom."\n'
            "   - Every square bracket in it is a blank to be LEFT as a blank unless the "
            "facts above supply the value. Do not complete one with a likely value."
        )

    return _FORMATTING_RULES_BODY.format(
        header_rules=f"{court_rule}\n{number_rule}", verification_rule=verification_rule)


# Kept as the neutral form, for any caller that has neither a court nor a
# document to hand.
FORMATTING_RULES = formatting_rules()


def taxonomy(key: str) -> dict[str, Any]:
    """The four-level classification for a template (master spec §33).

    Returned alongside a generated draft so a caller can group, report and
    filter on it without the flat key having to encode it — spec §63 is
    explicit that facts do not belong in the identifier.
    """
    tmpl = TEMPLATES.get(key)
    if not tmpl:
        return {}
    return {
        "family": tmpl["family"],
        "document_class": tmpl["document_class"],
        "document_type": tmpl["document_type"],
        "variant": tmpl["variant"],
    }
