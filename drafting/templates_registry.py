"""
Drafting template registry — the actual content Backend-main was missing.

Ported (not copied wholesale as a router) from Backend-mvp's drafting_router.py,
which had this data hardcoded inline. This module isolates the DATA only:
templates, tone instructions, language instructions, jurisdiction rules, and
the BNS/BNSS/BSA transition note. The generation logic lives in
drafting_router.py and uses Backend-main's own LLM adapter / evidence /
artifact pipeline — none of MVP's Ollama/Groq-specific plumbing is pulled in.

TEMPLATES content (sections, act hints) reflects the post-1 July 2024 Indian
criminal code transition (BNS/BNSS/BSA replacing IPC/CrPC/Evidence Act) —
keep this in sync if the underlying law changes further.
"""

from __future__ import annotations

# key -> {title, act_hint, sections}
TEMPLATES: dict[str, dict] = {
    # ── Criminal ──────────────────────────────────────────────────────────
    "bail_application": {
        "title": "Bail Application",
        "act_hint": "BNS 2023 / BNSS 2023 (formerly IPC/CrPC)",
        "sections": [
            "Court & Case Header", "Applicant / Petitioner Details", "FIR Details & Offence",
            "Custody Duration & Investigation Stage", "Grounds for Bail",
            "Personal Circumstances & Roots in Community",
            "Supporting Precedents (with principle extracted)",
            "Conditions Offered by Petitioner", "Prayer", "Verification",
        ],
    },
    "anticipatory_bail": {
        "title": "Anticipatory Bail Application",
        "act_hint": "Section 482 BNSS 2023 (formerly S.438 CrPC)",
        "sections": [
            "Court & Case Header", "Applicant Details", "Background & FIR / Complaint Details",
            "Apprehension of Arrest — Basis", "Grounds for Anticipatory Bail",
            "Absence of Flight Risk / Tampering Risk", "Supporting Precedents",
            "Conditions Offered", "Prayer", "Verification",
        ],
    },
    "quashing_petition": {
        "title": "Petition for Quashing of FIR / Proceedings",
        "act_hint": "Section 528 BNSS 2023 (formerly S.482 CrPC) / Article 226 Constitution",
        "sections": [
            "Court & Case Header", "Parties", "Jurisdiction", "Background & FIR / Proceedings",
            "Grounds for Quashing", "Prima Facie Case for Quashing",
            "Abuse of Process / No Cognizable Offence Disclosed", "Supporting Precedents",
            "Interim Stay Prayer (if any)", "Final Prayer", "Verification",
        ],
    },
    "discharge_application": {
        "title": "Application for Discharge",
        "act_hint": "Sections 250-252 BNSS 2023 (Sessions) / Section 263 BNSS (Magistrate)",
        "sections": [
            "Court & Case Header", "Accused / Applicant Details", "Charge Sheet / Chargeframe Details",
            "Grounds for Discharge", "Insufficient Material Against Accused", "No Prima Facie Case",
            "Supporting Precedents", "Prayer for Discharge", "Verification",
        ],
    },
    "revision_petition_criminal": {
        "title": "Criminal Revision Petition",
        "act_hint": "Sections 438-445 BNSS 2023 (formerly S.397-401 CrPC)",
        "sections": [
            "Court & Case Header", "Parties & Original Court Details", "Impugned Order / Judgment Details",
            "Grounds for Revision", "Illegality / Irregularity / Impropriety", "Supporting Precedents",
            "Prayer", "Verification",
        ],
    },
    # ── Civil ─────────────────────────────────────────────────────────────
    "plaint": {
        "title": "Civil Plaint",
        "act_hint": "CPC 1908 — Order VII Rule 1",
        "sections": [
            "Court & Case Header", "Parties & Addresses", "Jurisdiction (Territorial, Pecuniary, Subject-matter)",
            "Cause of Action — When & Where Arose", "Facts of the Case (Chronological)",
            "Legal Basis & Applicable Provisions", "Valuation & Court Fees", "Reliefs Claimed",
            "List of Documents", "Prayer", "Verification",
        ],
    },
    "written_statement": {
        "title": "Written Statement",
        "act_hint": "CPC 1908 — Order VIII",
        "sections": [
            "Court & Case Header", "Defendant / Respondent Details", "Preliminary Objections",
            "Para-wise Reply to Plaint", "Additional Facts in Defence", "Set-Off / Counter-claim (if any)",
            "Legal Grounds", "Supporting Precedents", "Prayer", "Verification",
        ],
    },
    "injunction_application": {
        "title": "Application for Injunction (Interim / Permanent)",
        "act_hint": "Order XXXIX Rules 1 & 2 CPC / Section 37-42 Specific Relief Act 1963",
        "sections": [
            "Court & Case Header", "Applicant & Respondent Details", "Background & Facts",
            "Three-Part Test: Prima Facie Case", "Three-Part Test: Irreparable Injury",
            "Three-Part Test: Balance of Convenience", "Applicable Provisions", "Supporting Precedents",
            "Undertaking as to Damages", "Prayer for Injunction", "Verification",
        ],
    },
    "appeal_civil": {
        "title": "First Appeal / Memorandum of Appeal",
        "act_hint": "Order XLI CPC / Section 96-99 CPC",
        "sections": [
            "Court & Case Header", "Appellant & Respondent Details", "Original Decree / Judgment Details",
            "Grounds of Appeal", "Substantial Questions of Law", "Factual Errors in Judgment",
            "Legal Errors in Judgment", "Supporting Precedents", "Prayer", "Verification",
        ],
    },
    "execution_application": {
        "title": "Execution Application",
        "act_hint": "Order XXI CPC",
        "sections": [
            "Court & Case Header", "Decree Holder & Judgment Debtor Details", "Decree / Award Details",
            "Grounds for Execution", "Mode of Execution Sought", "Assets / Property (if known)",
            "Prayer", "Verification",
        ],
    },
    "counter_claim": {
        "title": "Counter-Claim",
        "act_hint": "Order VIII Rule 6A CPC",
        "sections": [
            "Court & Case Header", "Counter-Claimant (Defendant) Details", "Original Suit Background",
            "Grounds for Counter-Claim", "Counter-Claim Allegations (Para-wise)",
            "Relief Sought in Counter-Claim", "Applicable Provisions", "Supporting Precedents",
            "Prayer", "Verification",
        ],
    },
    # ── Constitutional / Writ ────────────────────────────────────────────
    "writ_petition_hc": {
        "title": "Writ Petition (High Court — Article 226)",
        "act_hint": "Article 226 Constitution of India",
        "sections": [
            "Court & Case Header", "Parties", "Jurisdiction under Article 226", "Facts of the Case",
            "Questions of Law", "Grounds — Violation of Fundamental / Legal Rights",
            "Failure of the State / Authority", "Supporting Precedents",
            "Interim Relief Prayer (if any)", "Final Prayer", "Verification",
        ],
    },
    "writ_petition_sc": {
        "title": "Writ Petition (Supreme Court — Article 32)",
        "act_hint": "Article 32 Constitution of India",
        "sections": [
            "Court & Case Header", "Parties", "Jurisdiction under Article 32", "Statement of Facts",
            "Questions of Law", "Grounds — Violation of Fundamental Rights",
            "Why High Court Relief is Inadequate / Not Approached", "Supporting Precedents",
            "Interim Relief Prayer", "Final Prayer", "Verification",
        ],
    },
    # ── Notices & Communications ─────────────────────────────────────────
    "legal_notice": {
        "title": "Legal Notice",
        "act_hint": "As applicable to the cause of action",
        "sections": [
            "Advocate / Sender Details", "Addressee Details", "Subject Line", "Instructions of Client",
            "Background & Facts", "Legal Violations / Cause of Action", "Applicable Provisions",
            "Demand / Relief", "Time for Compliance", "Consequence of Non-Compliance", "Closing",
        ],
    },
    "reply_to_legal_notice": {
        "title": "Reply to Legal Notice",
        "act_hint": "General — no specific act",
        "sections": [
            "Advocate / Sender Details", "Original Notice Reference", "Denial of Allegations (Para-wise)",
            "Counter-Position of Client", "Legal Basis for Denial", "Demand / Counter-demand",
            "Closing Warning (if appropriate)",
        ],
    },
    # ── Family Law ────────────────────────────────────────────────────────
    "divorce_petition": {
        "title": "Divorce Petition",
        "act_hint": "Hindu Marriage Act 1955 / Special Marriage Act 1954 / IDMA 2019",
        "sections": [
            "Court & Case Header", "Petitioner & Respondent Details", "Date & Place of Marriage",
            "Ground(s) for Divorce (specify: cruelty / desertion / adultery / etc.)",
            "Detailed Facts Supporting the Ground", "Children & Custody Details (if applicable)",
            "Matrimonial Property / Maintenance", "Applicable Provisions", "Supporting Precedents",
            "Prayer", "Verification",
        ],
    },
    "maintenance_application": {
        "title": "Application for Maintenance",
        "act_hint": "Section 144 BNSS / Section 125 CrPC / Section 24 HMA / PWDVA 2005",
        "sections": [
            "Court & Case Header", "Applicant & Respondent Details", "Relationship & Dependency",
            "Income & Financial Circumstances of Respondent", "Applicant's Needs & Expenses",
            "Grounds for Maintenance", "Supporting Precedents", "Interim Maintenance Prayer (if urgent)",
            "Final Prayer", "Verification",
        ],
    },
    # ── Property / Revenue ────────────────────────────────────────────────
    "eviction_petition": {
        "title": "Eviction Petition",
        "act_hint": "Transfer of Property Act 1882 / State Rent Control Acts",
        "sections": [
            "Court & Case Header", "Landlord (Petitioner) & Tenant (Respondent) Details",
            "Property Description", "Tenancy History & Rent Agreed", "Ground(s) for Eviction",
            "Default / Breach Details", "Applicable Provisions (State Rent Act + TPA)",
            "Supporting Precedents", "Prayer", "Verification",
        ],
    },
    # ── Contracts & Commercial ────────────────────────────────────────────
    "contract_agreement": {
        "title": "Contract / Agreement",
        "act_hint": "Indian Contract Act 1872",
        "sections": [
            "Title, Date & Place of Execution", "Parties & Addresses", "Recitals (WHEREAS clauses)",
            "Definitions & Interpretation", "Scope of Work / Subject Matter",
            "Consideration & Payment Terms", "Rights & Obligations of Each Party",
            "Representations & Warranties", "Confidentiality & IP Rights",
            "Indemnification & Limitation of Liability", "Dispute Resolution (Arbitration / Courts)",
            "Governing Law & Jurisdiction", "Term, Termination & Amendment", "Force Majeure",
            "Signature Block & Execution",
        ],
    },
    "affidavit": {
        "title": "Affidavit",
        "act_hint": "Notaries Act 1952 / Oaths Act 1969",
        "sections": [
            "Court / Authority Header", "Deponent Details", "Solemn Affirmation",
            "Numbered Statement of Facts", "Verification Clause", "Notary / Commissioner Block",
        ],
    },
    "consumer_complaint": {
        "title": "Consumer Complaint",
        "act_hint": "Consumer Protection Act 2019",
        "sections": [
            "Forum / Commission Header", "Complainant & Opposite Party Details",
            "Jurisdiction (Pecuniary & Territorial)", "Facts of the Case",
            "Deficiency in Service / Unfair Trade Practice", "Loss / Damage Suffered",
            "Applicable Provisions (CPA 2019)", "Reliefs Sought (Refund / Compensation / Penalty)",
            "List of Documents", "Prayer", "Verification",
        ],
    },
    "research_memo": {
        "title": "Legal Research Memo",
        "act_hint": "General — no specific act",
        "sections": [
            "Header (To / From / Re / Date)", "Question(s) Presented", "Brief Answer",
            "Statement of Facts", "Discussion & Analysis", "Supporting Authorities",
            "Conclusion & Recommendation",
        ],
    },
}

ALIASES: dict[str, str] = {
    "bail": "bail_application", "bailable": "bail_application",
    "anticipatory": "anticipatory_bail", "ab": "anticipatory_bail",
    "quashing": "quashing_petition", "fir": "quashing_petition",
    "discharge": "discharge_application", "revision": "revision_petition_criminal",
    "suit": "plaint", "written": "written_statement", "ws": "written_statement",
    "injunction": "injunction_application", "interim": "injunction_application",
    "appeal": "appeal_civil", "execution": "execution_application", "counter": "counter_claim",
    "writ": "writ_petition_hc", "article226": "writ_petition_hc",
    "article32": "writ_petition_sc", "sc": "writ_petition_sc",
    "notice": "legal_notice", "legal": "legal_notice", "reply": "reply_to_legal_notice",
    "divorce": "divorce_petition", "maintenance": "maintenance_application",
    "alimony": "maintenance_application", "eviction": "eviction_petition", "tenant": "eviction_petition",
    "contract": "contract_agreement", "agreement": "contract_agreement", "memo": "research_memo",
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

CRIMINAL_TEMPLATE_KEYS = {
    "bail_application", "anticipatory_bail", "quashing_petition",
    "discharge_application", "revision_petition_criminal",
}

FORMATTING_RULES = """
FORMATTING RULES FOR INDIAN COURTS (NON-NEGOTIABLE):

1. DOCUMENT HEADER
   - Court name in FULL CAPS, centred: "IN THE HIGH COURT OF [STATE] AT [CITY]"
   - Case number line: e.g., "BAIL APPLICATION NO. [CASE_NO] OF [YEAR]"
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
   - Full name on first mention: "Section 482 of the Code of Criminal Procedure, 1973 (hereinafter 'CrPC')"
   - Case citations: "[Case Name] [(Year)] [Volume] [Reporter] [Page]" e.g., "Arnesh Kumar v. State of Bihar (2014) 8 SCC 273"
   - For every case cited: state the HOLDING or PRINCIPLE in 1-2 sentences, not just the name

5. FORMAL LANGUAGE
   - "It is most respectfully submitted that..."
   - "This Hon'ble Court may be pleased to..."
   - "It is humbly prayed that..."
   - Never "please", never "kindly"

6. PRAYER CLAUSE
   - Start: "WHEREFORE, IT IS MOST RESPECTFULLY PRAYED THAT THIS HON'BLE COURT MAY BE PLEASED TO:"
   - Numbered prayer items: (i), (ii), (iii)...
   - End: "AND FOR SUCH OTHER AND FURTHER RELIEF(S) AS THIS HON'BLE COURT MAY DEEM FIT AND PROPER IN THE FACTS AND CIRCUMSTANCES OF THE CASE."
   - Final line: "AND AS IN DUTY BOUND, THE PETITIONER SHALL EVER PRAY."

7. VERIFICATION CLAUSE
   - "VERIFICATION: I, [NAME], [son/daughter] of [FATHER'S NAME], aged [AGE] years, resident of [ADDRESS], do hereby solemnly verify that the contents of paragraphs [X] to [Y] above are true and correct to my personal knowledge, and that nothing material has been concealed therefrom."
   - Signed at [PLACE] on [DATE]

8. SIGNATURE BLOCK -- right-aligned, place/date, advocate name, "Advocate for the Petitioner", enrolment number.

9. PLACEHOLDERS -- use [SQUARE_BRACKET_PLACEHOLDERS] for every value not provided (e.g. [CASE_NO], [DATE_OF_ARREST], [AGE], [ADDRESS]). Do NOT explain placeholders in the text.

10. DO NOT INCLUDE any preamble, "Here is the draft..." commentary, AI disclaimers, or anything after the signature block.
"""


def get_template(key: str) -> dict | None:
    return TEMPLATES.get(key)
