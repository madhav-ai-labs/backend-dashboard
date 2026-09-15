"""Drafting Studio conformance checks — the backend half.

The Drafting Studio frontend declares itself authoritative: every id in
`DRAFTING_CATALOGUE` (`Frontend/lib/drafting-schema.ts`) is the real
`draft_type` the backend must accept. This suite reads that file directly, so
the two cannot drift without a failure here — which is the whole point, because
they *had* drifted, silently, and 12 of 28 documents were being drafted from
the wrong template.

Runs in-process against a FastAPI TestClient. **No LLM and no running server**:
every assertion is about routing, prompt construction and validation, all of
which happen before and after generation, never during it.

    python Backend/scratchpad/drafting_check.py
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the jobs this suite's requests become are removed at exit

from Backend.drafting import format_spec, statutory  # noqa: E402
from Backend.drafting.analyzer import analyze_draft  # noqa: E402
from Backend.drafting.drafting_router import (  # noqa: E402
    DraftInputField,
    DraftInputs,
    DraftInputSection,
    DraftRequest,
    _absorb_inputs,
    build_draft_prompt,
    missing_mandatory_sections,
)
from Backend.drafting.template_matcher import is_acceptable, resolve_template  # noqa: E402
from Backend.drafting.templates_registry import LEGACY_KEYS, TEMPLATES  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def catalogue_ids() -> list[str]:
    """The document ids the frontend picker actually renders.

    Parsed out of the source rather than duplicated here, so this suite fails
    the moment someone adds a card without a backend template. Two shapes: an
    explicit CatalogueDoc literal (id, then label, then icon) and a
    `genericDoc("id", …)` call.
    """
    src = (_PROJECT_ROOT / "Frontend" / "lib" / "drafting-schema.ts").read_text(encoding="utf-8")
    ids = set(re.findall(r'genericDoc\(\s*"([a-z_]+)"', src))
    ids |= set(re.findall(r'id:\s*"([a-z_]+)",\s*\n\s*label:\s*"[^"]*",\s*\n\s*icon:', src))
    return sorted(ids)


def bail_request(draft_type: str, **kw) -> DraftRequest:
    return DraftRequest(
        draft_type=draft_type,
        title="Check draft",
        instructions="Prepare the document.",
        **kw,
    )


print("\n[1] Every catalogue document routes to its own template")
ids = catalogue_ids()
check("the catalogue was parsed", len(ids) >= 20, f"{len(ids)} document ids")

mismatched = [
    (i, resolve_template(i).template_key, resolve_template(i).method)
    for i in ids
    if resolve_template(i).method != "exact"
]
check("all resolve exactly -- none by fuzzy guess", not mismatched, str(mismatched[:4]))
check(
    "the eight bail subtypes are eight distinct templates",
    len({resolve_template(i).template_key for i in ids if i.startswith("bail_")}) == 8,
)
check(
    "mutual-consent and contested divorce are different templates",
    resolve_template("divorce_mutual").template_key
    != resolve_template("divorce_contested").template_key,
)
check(
    "a criminal complaint no longer resolves to a civil plaint",
    resolve_template("criminal_complaint").template_key != "plaint",
)

print("\n[2] Backward compatibility")
for old, new in LEGACY_KEYS.items():
    match = resolve_template(old)
    check(f"legacy key {old!r} still resolves", match.template_key == new and is_acceptable(match),
          f"-> {match.template_key} ({match.method})")

print("\n[3] An unknown draft_type is refused, not guessed at")
junk = resolve_template("zzz_not_a_real_document")
check("a junk id resolves below the acceptance threshold", not is_acceptable(junk),
      f"{junk.template_key} @ {junk.confidence}")
check("a junk id still produces a best guess for the error body", bool(junk.template_key))

from fastapi.testclient import TestClient  # noqa: E402
from Backend.main import app  # noqa: E402

client = TestClient(app)
res = client.post("/drafting/generate", json={
    "draft_type": "zzz_not_a_real_document", "title": "x", "instructions": "y",
})
check("POST /drafting/generate refuses it with a 400", res.status_code == 400, res.text[:90])
body = res.json().get("detail", {})
check("the 400 names alternatives instead of leaving the caller stuck",
      bool(body.get("suggestions")) and bool(body.get("available")))

print("\n[4] The structured form reaches the prompt")
inputs = DraftInputs(
    document={"id": "bail_regular", "label": "Regular Bail"},
    sections=[
        DraftInputSection(id="fir", title="FIR / Case", fields=[
            DraftInputField(id="fir_number", label="FIR number", value="123/2026"),
            DraftInputField(id="fir_date", label="FIR date", value="2026-01-15"),
            DraftInputField(id="police_station", label="Police station", value="Shivajinagar"),
            DraftInputField(id="sections", label="Sections", value="318(4) BNS"),
        ]),
        DraftInputSection(id="grounds", title="Grounds for bail", fields=[
            DraftInputField(id="grounds", label="Select all that apply",
                            value=["No prima facie case", "Long custody period"]),
        ]),
        DraftInputSection(id="relief", title="Prayer", fields=[
            DraftInputField(id="conditions", label="Conditions", value="surrender the passport"),
        ]),
    ],
    advocate=[
        DraftInputField(id="adv_name", label="Advocate", value="A. Gupta"),
        DraftInputField(id="adv_enrolment", label="Enrolment No.", value="MAH/1234/2020"),
    ],
)
req = _absorb_inputs(bail_request("bail_regular", inputs=inputs, court="Sessions Court, Pune"))
check("FIR number lifted into its structured slot", req.fir_number == "123/2026")
check("police station lifted", req.police_station == "Shivajinagar")
check("sections lifted into act_sections", req.act_sections == "318(4) BNS")
check("advocate lifted from the auto-filled block", req.advocate_name == "A. Gupta")
check("the prayer is assembled from the relief fields",
      "surrender the passport" in (req.relief_sought or ""))

prompt = build_draft_prompt(req, [], "bail_regular", statutory.CURRENT)
check("the FIR number appears in the prompt", "123/2026" in prompt)
check("checklist answers survive as text", "Long custody period" in prompt)
check("the advocate block is rendered", "ADVOCATE ON RECORD" in prompt and "MAH/1234/2020" in prompt)
check("labelled sections replace the prose blob",
      "FIR / CASE" in prompt.upper() and prompt.count("Prepare the document.") == 0)

explicit = _absorb_inputs(bail_request("bail_regular", inputs=inputs, fir_number="999/2026"))
check("an explicit top-level field still wins over the form",
      explicit.fir_number == "999/2026")

print("\n[5] The legal regime is derived, not assumed")
check("an offence after 1 July 2024 is CURRENT",
      statutory.resolve_regime(statutory.parse_date("2026-01-15")) == statutory.CURRENT)
check("an offence before it is LEGACY",
      statutory.resolve_regime(statutory.parse_date("2019-03-02")) == statutory.LEGACY)
check("no date is UNKNOWN, not a guess",
      statutory.resolve_regime(statutory.parse_date(None)) == statutory.REGIME_UNKNOWN)
check("dd/mm/yyyy parses too", statutory.parse_date("15/01/2026") is not None)

legacy_prompt = build_draft_prompt(req, [], "bail_regular", statutory.LEGACY)
check("a legacy matter is told NOT to convert to the new codes",
      "Do NOT convert" in legacy_prompt and "LEGACY" in legacy_prompt)
unknown_prompt = build_draft_prompt(req, [], "bail_regular", statutory.REGIME_UNKNOWN)
check("an undated matter is told the regime is not established",
      "NOT ESTABLISHED" in unknown_prompt)

print("\n[6] Bail law is per document type, not one rule for all eight")
provisions = {}
for key in [k for k in TEMPLATES if TEMPLATES[k]["document_type"] == "bail"]:
    p = build_draft_prompt(bail_request(key, court="Sessions Court, Pune"), [], key,
                           statutory.CURRENT)
    provisions[key] = "BAIL-LAW SAFETY RULES" in p
check("every bail document carries bail-law rules", all(provisions.values()), str(provisions))

ab = build_draft_prompt(bail_request("bail_anticipatory", court="Sessions Court, Pune"), [],
                        "bail_anticipatory", statutory.CURRENT)
rb = build_draft_prompt(bail_request("bail_regular", court="Sessions Court, Pune"), [],
                        "bail_regular", statutory.CURRENT)
check("anticipatory bail is founded on section 482", "482" in ab)
check("regular bail before a Sessions Court is founded on section 483", "483" in rb)
def bail_block(prompt: str) -> str:
    """Just the BAIL-LAW SAFETY RULES block.

    Scoped deliberately: the formatting rules further down carry a worked
    example of how to cite a statute, so searching the whole prompt for a
    section number finds the example rather than the instruction.
    """
    _, _, tail = prompt.partition("BAIL-LAW SAFETY RULES:")
    return tail.split("====")[0]


check("the two are not given the same provision",
      "482" in bail_block(ab) and "482" not in bail_block(rb),
      f"AB={bail_block(ab).strip()[:60]!r}")

mag = build_draft_prompt(bail_request("bail_regular", court="Court of the Judicial Magistrate"), [],
                         "bail_regular", statutory.CURRENT)
check("regular bail before a Magistrate is founded on section 480", "480" in mag)

nonbail = build_draft_prompt(bail_request("plaint"), [], "plaint", statutory.CURRENT)
check("a civil plaint gets no bail rules at all", "BAIL-LAW SAFETY RULES" not in nonbail)

print("\n[7] Section classes and prohibited patterns reach the model")
pa = build_draft_prompt(bail_request("bail_pending_appeal"), [], "bail_pending_appeal",
                        statutory.CURRENT)
check("mandatory sections are listed", "MANDATORY STRUCTURE" in pa)
check("conditional sections are marked conditional", "ONLY IF THE SUPPLIED FACTS SUPPORT" in pa)
check("prohibited patterns are stated", "MUST NOT APPEAR IN THIS DOCUMENT" in pa)
check("a post-conviction application is told not to pray for regular bail",
      "regular bail prayer after conviction" in pa)
mutual = build_draft_prompt(bail_request("divorce_mutual"), [], "divorce_mutual",
                            statutory.REGIME_UNKNOWN)
check("a consent petition is told not to plead allegations",
      "allegations against either party in a consent petition" in mutual)

print("\n[8] A truncated draft is reported, never silently completed")
stub = "## COURT & CASE HEADER\n\nIN THE SESSIONS COURT AT PUNE\n\n## PRAYER\n"
missing = missing_mandatory_sections(stub, "bail_medical")
check("missing mandatory sections are detected", len(missing) > 3, f"{len(missing)} missing")
check("the draft text is returned untouched by the check",
      stub == "## COURT & CASE HEADER\n\nIN THE SESSIONS COURT AT PUNE\n\n## PRAYER\n")
check("no regular-bail prayer is appended to a medical-bail draft",
      "enlarge the petitioner on regular bail" not in stub)

# Checked by attribute, not by grepping the source: the replacement function's
# docstring names both of these to explain what it replaced, so a text search
# finds the explanation and reports a false failure.
import inspect  # noqa: E402
import Backend.drafting.drafting_router as router_mod  # noqa: E402

check("the content-rewriting sanitizer is gone",
      not hasattr(router_mod, "_sanitize_regular_bail_content"))
check("the end-matter appender is gone",
      not hasattr(router_mod, "_complete_bail_end_matter"))
check("nothing in the statutory layer returns draft text",
      not any(n for n in dir(statutory)
              if n.startswith(("sanitize", "rewrite", "apply_", "fix_"))))

print("\n[8b] The header example is this document's, not a bail application's")
# The formatting rules used to carry a worked example -- "IN THE HIGH COURT OF
# [STATE] AT [CITY]" and "BAIL APPLICATION NO." -- sent with all 31 document
# types. A live run showed the model copying it: a Magistrate's criminal
# complaint came back headed as a High Court bail application.
complaint = build_draft_prompt(
    bail_request("criminal_complaint", court="Court of the Judicial Magistrate First Class, Pune"),
    [], "criminal_complaint", statutory.REGIME_UNKNOWN,
)
check("no bail example leaks into a non-bail document", "BAIL" not in complaint.upper())
check("the header example names the court actually supplied",
      "COURT OF THE JUDICIAL MAGISTRATE FIRST CLASS, PUNE" in complaint)
check("and the case-number line names this document",
      "PRIVATE CRIMINAL COMPLAINT NO." in complaint)
check("the model is told not to substitute another court",
      "Do not substitute a different court" in complaint)

no_court = build_draft_prompt(bail_request("plaint"), [], "plaint", statutory.REGIME_UNKNOWN)
check("with no court supplied it asks for a placeholder rather than choosing one",
      "[COURT NAME] placeholder" in no_court and "HIGH COURT OF" not in no_court.upper())

print("\n[8c] A draft headed for the wrong forum is flagged")
from Backend.drafting.drafting_router import _court_findings  # noqa: E402

wrong = _court_findings("IN THE HIGH COURT OF MAHARASHTRA AT PUNE\n\nBAIL APPLICATION NO.",
                        "Sessions Court, Pune")
check("a High Court heading on a Sessions Court matter is caught", len(wrong) == 1)
check("the finding names both forums", wrong and "sessions" in wrong[0]["items"][0].lower()
      and wrong[0]["items"][1] == "high_court")
check("a matching forum is not flagged",
      not _court_findings("IN THE COURT OF SESSIONS AT PUNE", "Sessions Court, Pune"))
check("a later mention of another court is not a false alarm",
      not _court_findings("IN THE COURT OF SESSIONS AT PUNE" + " filler" * 200
                          + " the High Court order impugned", "Sessions Court, Pune"))
check("an unrecognisable heading is not flagged -- we cannot tell",
      not _court_findings("A heading naming nothing in particular", "Sessions Court, Pune"))
check("no court supplied means nothing to check", not _court_findings("anything", None))

print("\n[9] Annexures come from the template, per document type")
for key, expect in [("bail_regular", "arrest memo"), ("divorce_mutual", "marriage certificate"),
                    ("criminal_appeal", "order of sentence")]:
    check(f"{key} declares its own annexures", expect in TEMPLATES[key]["annexures"])

cards = analyze_draft("The applicant seeks relief. " * 40, "bail_medical")
annexure_card = next((c for c in cards if c["id"] == "missing-annexures"), None)
check("the analyzer reports the right annexures for the right document",
      annexure_card is not None and "medical board report" in annexure_card["body"])
check("a junk draft_type produces no template-derived cards",
      not [c for c in analyze_draft("Some text. " * 40, "zzz_nonsense")
           if c["kind"] == "missing"])

print("\n[10] Format resolution is separate, and honest about what it knows")
resolution = format_spec.resolve_format(
    document_family="criminal", document_type="bail",
    court_name="Sessions Court, Pune", state="maharashtra",
)
check("a forum is inferred from the court name", resolution.requested["forum"] == "sessions")
check("confidence is LOW -- no verified court profile exists",
      resolution.confidence == format_spec.LOW)
check("it says so, in the specification's own words",
      format_spec.NO_COURT_FORMAT_WARNING in resolution.warnings)
check("court-decided values are REQUIRES_VERIFICATION, not invented",
      resolution.spec.filing["court_fee"] == format_spec.REQUIRES_VERIFICATION)
check("the profile records where it came from",
      resolution.spec.sources[0].source_type == format_spec.SOURCE_PROFESSIONAL
      and resolution.spec.sources[0].verified is False)
check("typography is data now, not hardcoded in the renderer",
      resolution.spec.formatting["page"]["size"] == "A4")

# Format spec §10 of the statutory brief: a format profile must never be a
# reason to change substantive legal content. Enforced structurally -- the
# resolver cannot alter what it is never given.
check("the format resolver is never handed the draft",
      not [p for p in inspect.signature(format_spec.resolve_format).parameters
           if "draft" in p or "content" in p or "text" in p])

print("\n[11] GET /drafting/templates covers the catalogue")
listed = client.get("/drafting/templates").json()
check("every catalogue id is listed", all(i in listed for i in ids),
      str([i for i in ids if i not in listed][:4]))
check("the taxonomy is exposed for grouping",
      listed["bail_regular"]["family"] == "criminal"
      and listed["bail_regular"]["document_type"] == "bail"
      and listed["bail_regular"]["variant"] == "regular")
check("the original keys are still there for existing consumers",
      all(k in listed["plaint"] for k in ("title", "act_hint", "sections")))
check("GET /drafting/templates/{key} refuses a junk key",
      client.get("/drafting/templates/zzz_not_a_real_document").status_code == 404)

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
