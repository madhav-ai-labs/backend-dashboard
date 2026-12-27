"""A draft states what it was told, and leaves a visible blank for the rest.

    Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/draft_facts_check.py

The defects this is built against, from an advocate who generated one draft of
all 28 document types on 23 December 2026 and read every one:

* **Every draft ended in a verification swearing the contents true "to my
  personal knowledge", and not one of the particulars in it had been typed.**
  Four different clients across five drafts were "aged thirty-five"; the same
  client's father was "Late Shri Ramesh Arora" in one draft and alive in the
  next. A false particular in a verification is a false statement on oath.
* **An unanswered Yes/No was sent as "No".** The worst instance: the bail
  application swore that no earlier bail application had been made, where there
  had been at least four. The same cause made one draft say "No charge-sheet has
  been filed" and, in the next line, that a final report was submitted on 31
  March 2021.
* **The forms never asked who the client is.** A contested divorce where the
  husband had struck the wife came back with the husband as petitioner saying
  she struck him, then gave her custody and ordered her to pay him maintenance.
* **Prayers that damage the client.** A default bail application asked the court
  to direct the police to complete the investigation -- the omission the
  application exists to rely on. A criminal appeal for an accused asked for
  further investigation and forensic testing of the weapon.

Everything asserted here is a mechanism: what the form collects, what the prompt
carries, and what the closed lists contain. **No model is called**, so a failure
is a change in this code and never a model having a bad day. What the model then
does with a prompt that no longer contradicts itself is a question only a real
generation answers -- `scratchpad/draft_window_accept.py` is where that lives.

⚠️ The prayer lists in `templates_registry._PRAYERS` are legal content and are
the advocate's to confirm. This suite asserts their SHAPE -- that every template
has one, that the five documents addressed to nobody have none, and that the
specific wrong turns above are named -- and never that a given prayer is the
right one for a forum.
"""

from __future__ import annotations

import sys

from authz_fixture import Suite

from Backend.drafting import particulars
from Backend.drafting.analyzer import analyze_draft
from Backend.drafting.drafting_router import (
    NOT_ANSWERED,
    DraftInputField,
    DraftInputs,
    DraftInputSection,
    DraftRequest,
    _absorb_inputs,
    _flatten_inputs,
    _inputs_block,
    _party_role,
    build_draft_prompt,
    build_refine_prompt,
)
from Backend.drafting.templates_registry import TEMPLATES, prayer_plan

s = Suite("a draft states what it was told and blanks the rest")


def field(fid: str, label: str, value="", answered: bool = True) -> DraftInputField:
    return DraftInputField(id=fid, label=label, value=value, answered=answered)


def inputs(*fields: DraftInputField, client=None, document="bail_regular") -> DraftInputs:
    return DraftInputs(
        document={"id": document, "label": "Regular Bail Application"},
        sections=[DraftInputSection(id="s", title="Bail history", fields=list(fields))],
        client=list(client) if client else None,
    )


# ---------------------------------------------------------------------------

s.section("[1] an unanswered question is not an answer")

ASKED = "Any previous bail application?"
unanswered = inputs(field("previous_bail", ASKED, "", answered=False))
answered_no = inputs(field("previous_bail", ASKED, False))
answered_yes = inputs(field("previous_bail", ASKED, True))

s.check("an unanswered Yes/No reaches the prompt as NOT ANSWERED",
        NOT_ANSWERED in _inputs_block(unanswered), _inputs_block(unanswered))
s.check("and is not rendered as a No",
        "No" not in _inputs_block(unanswered).split(":")[-1], _inputs_block(unanswered))
s.check("an answered No still says No", _inputs_block(answered_no).endswith("No"),
        _inputs_block(answered_no))
s.check("an answered Yes still says Yes", _inputs_block(answered_yes).endswith("Yes"))
s.check("the question itself is carried either way, never dropped",
        ASKED in _inputs_block(unanswered))

# The field defaults to answered, so a client that predates this change is read
# exactly as it was.
s.check("a field with no `answered` key counts as answered",
        DraftInputField(id="x", label="x", value=True).answered is True)

s.section("[1b] and an unanswered question fills no request slot")

# `_absorb_inputs` writes the request's own top-level slots from the form. An
# unanswered field must not reach them, or "NOT ANSWERED" becomes the FIR number.
chargesheet_blank = DraftInputs(
    document={"id": "bail_default", "label": "Default Bail"},
    sections=[DraftInputSection(id="s", title="Investigation", fields=[
        field("chargesheet_filed", "Charge-sheet filed?", "", answered=False),
        field("fir_number", "FIR number", "", answered=False),
    ])],
)
s.check("an unanswered field is absent from the flattened answers",
        "chargesheet_filed" not in _flatten_inputs(chargesheet_blank),
        sorted(_flatten_inputs(chargesheet_blank)))

absorbed = _absorb_inputs(DraftRequest(
    draft_type="bail_default", title="t", instructions="i", inputs=chargesheet_blank))
s.check("so `charge_sheet_filed` stays None rather than becoming False",
        absorbed.charge_sheet_filed is None, absorbed.charge_sheet_filed)
s.check("and no slot is filled with the words NOT ANSWERED",
        absorbed.fir_number is None, absorbed.fir_number)

# The whole point: the criminal block must not state a position either way.
s.check("the criminal details block says nothing about the charge-sheet",
        "Charge sheet status" not in build_draft_prompt(absorbed, [], "bail_default"))

answered_filed = DraftInputs(
    document={"id": "bail_default", "label": "Default Bail"},
    sections=[DraftInputSection(id="s", title="Investigation", fields=[
        field("chargesheet_filed", "Charge-sheet filed?", False),
    ])],
)
s.check("but an answered No is still carried to the request",
        _absorb_inputs(DraftRequest(draft_type="bail_default", title="t", instructions="i",
                                    inputs=answered_filed)).charge_sheet_filed is False)

# ---------------------------------------------------------------------------

s.section("[2] the verification is built from the form, not written by the model")

FULL = [
    field("husband_name", "Full name", "Rajesh Kumar Sharma"),
    field("husband_parent", "Father's name", "Shri Mohan Lal Sharma"),
    field("husband_age", "Age", "44"),
    field("husband_address", "Address", "12 MG Road, Pune 411001"),
    field("husband_occupation", "Occupation", "Schoolteacher"),
]
PARTIAL = [FULL[0], FULL[3]]  # the generic form's old pair: name and address only

full = particulars.read(FULL)
partial = particulars.read(PARTIAL)

s.check("every particular the form carries reaches the clause",
        all(x in particulars.verification(full)
            for x in ("Rajesh Kumar Sharma", "Shri Mohan Lal Sharma", "44", "12 MG Road")))
s.check("nothing is reported missing when the form is complete", not full.missing, full.missing)

s.check("a particular the form does not carry becomes a visible blank",
        "[AGE NOT PROVIDED]" in particulars.verification(partial),
        particulars.verification(partial))
s.check("and so does the parent", "[FATHER OR MOTHER NAME NOT PROVIDED]" in particulars.verification(partial))
s.check("both are reported as missing by name",
        partial.missing == ["FATHER OR MOTHER NAME", "AGE", "OCCUPATION"], partial.missing)
s.check("the name and address that WERE given are not blanked",
        "Rajesh Kumar Sharma" in particulars.verification(partial)
        and "12 MG Road" in particulars.verification(partial))

# The acceptance criterion the report wrote: "a form with no age or parent
# produces a draft with blanks for both."
s.check("the blank is a sentence, not a bare label -- [AGE] reads as the template's own example",
        particulars.blank("AGE") == "[AGE NOT PROVIDED]")

# A blank nobody notices is not a blank. The checks panel has to see it.
drafted = (
    "<h2>Verification</h2><p>" + particulars.verification(partial) + "</p>"
)
cards = analyze_draft(drafted, "bail_regular")
blanks = [c for c in cards if c["id"] == "clause-placeholders"]
s.check("the checks panel flags it as a placeholder left in the draft", bool(blanks),
        [c["id"] for c in cards])
if blanks:
    listed = " ".join(blanks[0]["items"])
    s.check("and names the age among them", "AGE NOT PROVIDED" in listed, listed)

s.check("an unanswered Yes/No in the client block counts as absent",
        particulars.read([field("p_age", "Age", "", answered=False)]).age == "")

s.section("[2b] the clause is handed over finished, and says so")

block = particulars.block(FULL, role="PETITIONER")
s.check("the prompt block tells the model to reproduce it exactly",
        "EXACTLY as written" in block)
s.check("and not to replace a placeholder with a likely value",
        "replace a placeholder with a likely value" in block.replace("\n", " "))
s.check("the particulars are stated as the complete set",
        "THESE ARE EVERY ONE THE FORM CARRIES" in block)
s.check("a form with no client block changes the prompt not at all",
        particulars.block(None) == "" and particulars.block([]) == "")

s.section("[2c] the list of what may never be supplied")

s.check("it names the particulars the drafts actually invented",
        all(any(w in k for k in particulars.NEVER_INVENT)
            for w in ("parent", "age", "address", "occupation", "children")),
        particulars.NEVER_INVENT)

# ---------------------------------------------------------------------------

s.section("[3] the client's own side decides the cause title")

s.check("a bail applicant is an applicant, not a petitioner",
        _party_role(TEMPLATES["bail_regular"], "bail_regular") == "APPLICANT")
s.check("a plaint's client is the plaintiff",
        _party_role(TEMPLATES["plaint"], "plaint") == "PLAINTIFF")
s.check("a written statement's client is the DEFENDANT, the other side of the same class",
        _party_role(TEMPLATES["written_statement"], "written_statement") == "DEFENDANT")
s.check("an appellant is an appellant",
        _party_role(TEMPLATES["criminal_appeal"], "criminal_appeal") == "APPELLANT")
s.check("a deponent is a deponent", _party_role(TEMPLATES["affidavit"], "affidavit") == "DEPONENT")
s.check("a legal notice has a client and no procedural role",
        _party_role(TEMPLATES["legal_notice"], "legal_notice") == "CLIENT")
s.check("every template resolves to some role",
        all(_party_role(t, k) for k, t in TEMPLATES.items()))

# ---------------------------------------------------------------------------

s.section("[4] a prayer comes from a closed list")

NO_PRAYER = ("legal_notice", "reply_to_legal_notice", "affidavit", "research_memo",
             "contract_agreement")

s.check("every template has prayer rules",
        all(TEMPLATES[k].get("prayers") or TEMPLATES[k].get("never_pray") for k in TEMPLATES),
        [k for k in TEMPLATES if not (TEMPLATES[k].get("prayers") or TEMPLATES[k].get("never_pray"))])
s.check("every template that pleads before a court has a permitted list",
        all(TEMPLATES[k]["prayers"] for k in TEMPLATES if k not in NO_PRAYER),
        [k for k in TEMPLATES if k not in NO_PRAYER and not TEMPLATES[k]["prayers"]])

for key in NO_PRAYER:
    s.check(f"{key} has no prayer clause at all", not TEMPLATES[key]["prayers"])
s.check("and the prompt says so in those words",
        all("THIS DOCUMENT HAS NO PRAYER CLAUSE" in prayer_plan(k) for k in NO_PRAYER))
s.check("the reply is told not to ask a court to make the other side withdraw its letter",
        "withdraw the notice" in prayer_plan("reply_to_legal_notice"))
s.check("and none of the five is left able to pray to a court",
        all("Hon'ble Court may be pleased to" in prayer_plan(k) for k in NO_PRAYER))

s.section("[4b] the prayers that damaged the client are named as prohibited")

default_bail = prayer_plan("bail_default")
s.check("default bail must not ask for the charge-sheet it says is missing",
        "charge-sheet" in default_bail and "MUST NOT BE ASKED FOR" in default_bail)
s.check("and the reason is stated, not just the prohibition",
        "destroy the right being claimed" in default_bail.replace("\n", " "))
s.check("default bail may still ask for the statutory release itself",
        "statutory bail" in default_bail)

appeal = prayer_plan("criminal_appeal")
s.check("a criminal appeal must not ask for further investigation",
        "further investigation" in appeal)
s.check("nor for a fresh FIR or forensic testing", "fresh FIR" in appeal and "forensic testing" in appeal)
s.check("but may still ask for the conviction to be set aside",
        "set aside the conviction" in appeal)

s.check("anticipatory bail must not ask the police to stop investigating",
        "restraining the police from investigating" in prayer_plan("bail_anticipatory"))
s.check("temporary bail must not undertake not to travel where travel is the purpose",
        "inconsistent with the purpose" in prayer_plan("bail_temporary"))
s.check("an eviction petition must not plead that the tenancy subsists",
        "tenancy subsists" in prayer_plan("eviction_petition"))
s.check("a contested divorce must not pray for relief in the respondent's favour",
        "reverses the sides" in prayer_plan("divorce_contested").replace("\n", " "))
s.check("a maintenance application must not direct the applicant to pay",
        "APPLICANT pay anything" in prayer_plan("maintenance_application"))
s.check("a written statement must not claim affirmative relief without a counter-claim",
        "counter-claim" in prayer_plan("written_statement"))

s.check("no prompt-facing prayer string carries a non-ASCII marker",
        all(p.isascii() for k in TEMPLATES
            for p in (*TEMPLATES[k]["prayers"], *TEMPLATES[k]["never_pray"])),
        [p for k in TEMPLATES for p in (*TEMPLATES[k]["prayers"], *TEMPLATES[k]["never_pray"])
         if not p.isascii()][:1])

# ---------------------------------------------------------------------------

s.section("[5] the assembled prompt no longer contradicts itself")

req = _absorb_inputs(DraftRequest(
    draft_type="bail_regular",
    title="Regular Bail Application",
    instructions="",
    party_name="Rajesh Kumar Sharma",
    court="Sessions Court, Pune",
    use_evidence=False,
    inputs=inputs(field("previous_bail", ASKED, "", answered=False), client=FULL),
))
prompt = build_draft_prompt(req, [], "bail_regular")

s.check("it carries the verification clause already filled in",
        particulars.verification(full) in prompt)
s.check("it carries the permitted prayers", "PERMITTED PRAYERS" in prompt)
s.check("it carries the open question as open", NOT_ANSWERED in prompt)
s.check("it explains what NOT ANSWERED means",
        "It is NOT a \"no\" and NOT a \"yes\"" in prompt)
s.check("it forbids inventing a personal particular",
        "Do not invent any personal particular" in prompt)

# The instruction that defeated every rule above it.
s.check("it no longer claims the document could be filed as-is",
        "filed as-is" not in prompt.lower(), "filed as-is")
s.check("nor calls the document court-ready",
        "court-ready" not in prompt.lower())
s.check("it still demands every section be written out in full",
        "WRITTEN OUT IN FULL" in prompt)
s.check("and separates that from supplying particulars",
        "the placeholder is the finished answer" in prompt.replace("\n", " "))
s.check("a draft with visible blanks is called finished",
        "A draft carrying visible blanks is done" in prompt.replace("\n", " "))

# No real judgment may be used as a formatting example.
s.check("no judgment is offered as a citation example",
        "Arnesh Kumar" not in prompt and "SCC 273" not in prompt)
s.check("the citation shape is still given", "[Case Name]" in prompt)

s.section("[5b] and the documents that address no court say so in the prompt")

notice = build_draft_prompt(
    DraftRequest(draft_type="legal_notice", title="Legal Notice", instructions="Demand repayment.",
                 use_evidence=False),
    [], "legal_notice")
s.check("a legal notice's prompt states it has no prayer clause",
        "THIS DOCUMENT HAS NO PRAYER CLAUSE" in notice)
s.check("and tells it to call upon the recipient instead",
        "CALLS UPON the recipient" in notice)

s.section("[6] the model is given ONE verification clause, not two")

# Found by reading the assembled prompt rather than the diff: the formatting
# rules carried their own `[NAME] / [FATHER'S NAME] / [AGE]` specimen, which
# arrived directly beneath the real clause -- two clauses, and the second one a
# standing invitation to fill the blanks in. The same "worked example gets
# copied" bug this module already fixed once for the court header.
s.check("one verification clause reaches the model when the form supplies the particulars",
        prompt.count("VERIFICATION: I,") == 1, prompt.count("VERIFICATION: I,"))
s.check("and the specimen is replaced by a pointer to the real one",
        "already been drawn up for you from the form" in prompt)

bare = build_draft_prompt(
    DraftRequest(draft_type="affidavit", title="t", instructions="i", use_evidence=False),
    [], "affidavit")
s.check("a request with no client block still gets the specimen",
        "[FATHER'S NAME]" in bare)
s.check("and is told to leave its brackets as brackets",
        "LEFT as a blank" in bare)
s.check("so there is never a prompt with two of them",
        bare.count("VERIFICATION: I,") == 1, bare.count("VERIFICATION: I,"))

s.section("[7] the whole prompt still fits the window phase 17 set")

from Backend.llm import budget  # noqa: E402  -- read after the prompt exists

s.check("a drafting prompt with every new block fits the drafting budget",
        budget.estimate_tokens(prompt) < budget.prompt_budget(8192, 1600),
        (budget.estimate_tokens(prompt), budget.prompt_budget(8192, 1600)))

s.section("[8] the system prompt agrees with the prompt built around it")

# The register's own scan covers text a USER sees, so it never reaches a
# StylePreset -- and three sentences in the drafting preset contradicted this
# phase outright: "court-ready" (a forbidden claim, aimed at the model), a ban
# on "placeholder markers such as [Insert] or other bracketed filler text", and
# an instruction to OMIT an unknown fact. The prompt below supplies
# "[AGE NOT PROVIDED]" and requires "[NOT CONFIRMED]"; whichever instruction the
# model obeyed, it was disobeying the other.
import pathlib  # noqa: E402

from Backend.llm.adapter import _preset  # noqa: E402

_register = pathlib.Path(__file__).resolve().parents[1] / "compliance" / "claims_register.md"
_lines = [l[1:].strip() for l in _register.read_text(encoding="utf-8").splitlines()
          if l.startswith(">") and "\u00b7" in l]
FORBIDDEN = [w.strip() for line in _lines for w in line.split("\u00b7") if w.strip()]

# A scan whose word list came out empty passes everything and proves nothing.
s.check("the forbidden-claim list was actually parsed from the register",
        len(FORBIDDEN) > 20, len(FORBIDDEN))

for _style in ("drafting", "research", "brief"):
    _sp = _preset(_style).system_prompt
    _hits = [w for w in FORBIDDEN if w.lower() in _sp.lower()]
    s.check(f"the {_style} system prompt claims nothing the register forbids",
            not _hits, _hits)

drafting_sp = _preset("drafting").system_prompt
s.check("it no longer forbids the placeholders this phase supplies",
        "bracketed filler" not in drafting_sp)
s.check("and tells the model a supplied placeholder is the finished answer",
        "reproduce it exactly" in drafting_sp)
s.check("and not to invent a bracketed marker of its own either",
        "did not give you" in drafting_sp)

# ---------------------------------------------------------------------------
# [9] Phase 19: the register's scan reaches the backend's own text.
#
# ⛔ Why this scans RENDERED STRINGS and not files. A file scan over
# `Backend/` fails eleven modules, and most of them are honest: `treatment.py`
# is where "derived and never good law" is enforced, and `language.py` exists to
# mark an overclaim. The register is matched as a substring and cannot tell a
# prohibition from a claim, so scanning source would mean either eleven
# exceptions or eleven rewordings of correct code. Scanning what the product
# actually emits has neither problem -- a comment, a docstring and a variable
# name are all invisible to it, and every string a user or a model receives is
# in scope.
#
# ⚠️ This gap is why the same bug kept recurring. The register's own scan
# lives in `Frontend/scratchpad/contract-check.mjs` and reads
# `Frontend/{app,components,lib}`; it has never read the backend. Phase 18 found
# "court-ready" in the drafting StylePreset; phase 19 then found it in
# `review.py`'s prompt and in the refine instruction, and found "good law" in a
# finding body that a lawyer reads -- while `lib/data.ts` had been changed in
# phase 16 to stop saying exactly that. Two halves of one product disagreeing
# about a phrase one of them may not use.
# ---------------------------------------------------------------------------
s.section("[9] the backend's own text is scanned against the register too")

from Backend.drafting import review as _review, analyzer as _analyzer  # noqa: E402

_SPECIMEN = (
    "IN THE COURT OF THE LEARNED SESSIONS JUDGE\n\n"
    "APPLICATION UNDER SECTION 483 OF THE BNSS, 2023\n\n"
    "MOST RESPECTFULLY SHOWETH:\n\n"
    "1. That the applicant is a permanent resident of the address stated above.\n"
    "2. That reliance is placed on Gurbaksh Singh Sibbia v. State of Punjab, (1980) 2 SCC 565.\n\n"
    "PRAYER\n\nIt is therefore most respectfully prayed that this Hon'ble Court may be "
    "pleased to enlarge the applicant on bail.\n"
)

_rendered: dict[str, str] = {}

# Every prompt the drafting surface builds, as the model receives it.
try:
    _rendered["review prompt"] = _review.build_review_prompt(
        _SPECIMEN, TEMPLATES["bail_regular"], [])
except Exception as exc:  # noqa: BLE001
    s.check("the review prompt could be built", False, f"{type(exc).__name__}: {exc}")

try:
    _rendered["refine prompt"] = build_refine_prompt(
        _SPECIMEN, "tighten the grounds", "Regular Bail Application")
except Exception as exc:  # noqa: BLE001
    s.check("the refine prompt could be built", False, f"{type(exc).__name__}: {exc}")

# And every finding the analyzer puts in front of a lawyer. `verify_authorities`
# stays off: it would ask the corpus, and this suite holds no database.
try:
    _findings = _analyzer.analyze_draft(_SPECIMEN, "bail_regular")
    for i, f in enumerate(_findings):
        for field in ("title", "body"):
            if f.get(field):
                _rendered[f"finding {f.get('id', i)}.{field}"] = str(f[field])
    s.check("the analyzer produced findings to scan", bool(_findings), f"{len(_findings)} findings")
except Exception as exc:  # noqa: BLE001
    s.check("the analyzer ran", False, f"{type(exc).__name__}: {exc}")

_claims: list[str] = []
for _where, _text in _rendered.items():
    low = _text.lower()
    for _phrase in FORBIDDEN:
        if _phrase in low:
            _claims.append(f'{_where}: "{_phrase}"')

s.check("there is text to scan at all", len(_rendered) >= 3, f"{len(_rendered)} strings")
s.check("no prompt or finding makes a claim on the register",
        not _claims, "; ".join(_claims[:4]))

# The two the lawyer test and this phase each found, pinned by name so a
# reworded sentence cannot quietly bring either back.
_refine = _rendered.get("refine prompt", "")
_review_prompt = _rendered.get("review prompt", "")
s.check("the refine instruction no longer demands a court-ready document",
        bool(_refine) and "court-ready" not in _refine.lower(),
        "prompt not built" if not _refine else "")
s.check("the review prompt no longer asks for a court-ready replacement",
        bool(_review_prompt) and "court-ready" not in _review_prompt.lower(),
        "prompt not built" if not _review_prompt else "")
s.check("no finding tells a lawyer to check an authority is still good law",
        not any("good law" in v.lower() for k, v in _rendered.items() if k.startswith("finding")))

sys.stdout.flush()
s.finish()
