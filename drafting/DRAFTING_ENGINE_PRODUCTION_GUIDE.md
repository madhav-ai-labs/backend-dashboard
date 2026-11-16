# Madhav.ai Drafting Engine

The drafting engine produces first drafts of Indian court documents from a structured form, then
checks what it produced and reports problems for a lawyer to resolve. It does not file anything,
and it never edits a draft behind the lawyer's back.

## How it is built

Four layers, kept apart on purpose:

| Layer | File | Question it answers |
|---|---|---|
| Content template | `templates_registry.py` | What must this document say? |
| Statutory validation | `statutory.py` | Is the law cited right? Flags, never rewrites. |
| Format specification | `format_spec.py` | How must it be presented? |
| Filing specification | not built | What must accompany it? |

Around them: `drafting_router.py` (routes and generation), `template_matcher.py` (resolving a
`draft_type`), `content.py` (the canonical-HTML rule), `analyzer.py` (rules-based review),
`review.py` (model review), `refine.py` (measured edits), `pdf_export.py`.

And `docmodel/`, the document engine the Word interface runs on: `geometry.py` (twips, page sizes),
`profile.py` (the five-rung format ladder and its per-leaf provenance), `numbering.py` (clause
numbers, computed rather than typed), `docx_import.py`, `docx_export.py` and `authorities.py`.
`Backend/README.md` section "One document, one format" is the account of it; this guide covers
generation, and that one covers presentation.

Two rules run through all of it:

- **Nothing edits a draft after generation.** Problems are reported in the response and shown in
  the Insights panel. A correction is applied only when the lawyer presses Apply.
- **Stored draft content is always HTML.** `content.ensure_html` runs at every write. Plain text,
  Markdown, DOCX and PDF are projections of it.
- **Stored HTML is sanitised.** `ensure_html` keeps the tags and attributes a pleading uses and
  removes the rest: scripts, event handlers, forms, frames, remote images and stylesheets, and any
  link that is not `http`, `https` or `mailto`. HTML that is already clean is stored byte for byte.
  The PDF renderer is given no way to fetch a URL or read a local file, whatever the HTML says.
- **Text the model reads is fenced.** Retrieved passages and the draft being refined or reviewed
  reach the prompt inside a marked block, under a standing rule that what is inside is material and
  never an instruction (`llm/prompt_safety.py`). Any marker the model echoes is stripped before the
  draft is stored.

---

## Documents

There are 31 templates. `draft_type` is the key in the first column, which is also the document id
in the frontend catalogue (`DRAFTING_CATALOGUE` in `Frontend/lib/drafting-schema.ts`).

| `draft_type` | Document |
|---|---|
| **Criminal** | |
| `bail_regular` | Regular Bail Application |
| `bail_anticipatory` | Anticipatory Bail Application |
| `bail_interim` | Interim Bail Application |
| `bail_default` | Default / Statutory Bail Application |
| `bail_transit` | Transit Anticipatory Bail Application |
| `bail_medical` | Bail Application on Medical Grounds |
| `bail_temporary` | Temporary Bail Application |
| `bail_pending_appeal` | Application for Suspension of Sentence and Bail Pending Appeal |
| `quashing_petition` | Petition for Quashing of FIR / Proceedings |
| `discharge_application` | Application for Discharge |
| `criminal_complaint` | Private Criminal Complaint |
| `criminal_appeal` | Criminal Appeal |
| `revision_petition_criminal` | Criminal Revision Petition (no card in the studio) |
| **Civil** | |
| `plaint` | Civil Plaint |
| `written_statement` | Written Statement |
| `injunction_application` | Application for Injunction (Interim / Permanent) |
| `appeal_civil` | First Appeal / Memorandum of Appeal |
| `execution_application` | Execution Application |
| `counter_claim` | Counter-Claim (no card in the studio) |
| **Constitutional** | |
| `writ_petition_hc` | Writ Petition, High Court, Article 226 |
| `writ_petition_sc` | Writ Petition, Supreme Court, Article 32 |
| **Notice** | |
| `legal_notice` | Legal Notice |
| `reply_to_legal_notice` | Reply to Legal Notice |
| **Family** | |
| `divorce_mutual` | Petition for Divorce by Mutual Consent |
| `divorce_contested` | Petition for Divorce (Contested) |
| `maintenance_application` | Application for Maintenance |
| **Property, consumer, commercial, general** | |
| `eviction_petition` | Eviction Petition |
| `consumer_complaint` | Consumer Complaint |
| `contract_agreement` | Contract / Agreement (no card in the studio) |
| `affidavit` | Affidavit |
| `research_memo` | Legal Research Memo |

The eight bail entries are separate documents, not one template with a different title: their
inputs, argument blocks and prayers differ.

Each template lists its mandatory sections, conditional and optional sections, expected annexures,
prohibited patterns (a wrong court name, an invented case number, and so on), its legal regime and
the forums it can be filed in. `GET /drafting/templates` returns the registry.

### Resolving a `draft_type`

1. An exact key resolves.
2. A known alias resolves. Three older keys are aliases so existing drafts keep working:
   `bail_application` → `bail_regular`, `anticipatory_bail` → `bail_anticipatory`,
   `divorce_petition` → `divorce_contested`. There are also free-text conveniences such as
   `quashing`, `writ` and `notice`.
3. Anything else is fuzzy-matched against keys and titles. A score of 0.6 or more is accepted and
   logged as a possible drift between caller and registry.
4. Below that, the request is refused with **400 `unknown_draft_type`**, carrying the best guess,
   suggestions and the list of valid keys.

Step 4 matters. The engine used to draft from the nearest template however poor the match, which
produced a different document from the one requested with no error.

A template added here needs a card in the frontend catalogue, or an entry in
`BACKEND_ONLY_TEMPLATES`. `Frontend/scratchpad/contract-check.mjs` fails otherwise.

---

## Generating a draft

`POST /drafting/generate` (blocking) or `POST /drafting/generate/stream` (server-sent events).

| Field | Notes |
|---|---|
| `draft_type` | Required in practice; see above |
| `title`, `instructions` | Required. `instructions` is the prose brief. |
| `inputs` | The studio's structured form: `document`, `sections[]` of `fields[]`, `advocate` |
| `party_name`, `opposite_party`, `court`, `relief_sought` | Parties, forum and relief |
| `tone` | `formal` (default), `persuasive`, `aggressive`, `concise`, `consumer_friendly` |
| `language` | `english` (default), `hindi`, `kannada`, `marathi`, `tamil`, `telugu`, `bengali` |
| `jurisdiction` | A key such as `pan_india`, `delhi`, `maharashtra`, `supreme_court` (15 in all) |
| `act_sections`, `case_citations` | Provisions and authorities to work in |
| `fir_number`, `fir_date`, `police_station`, `custody_since`, `charge_sheet_filed` | Criminal matters |
| `suit_number`, `valuation` | Civil matters |
| `contract_date`, `consideration` | Contracts |
| `advocate_name`, `advocate_enroll` | Signature block |
| `matter_uid`, `session_uid` | Where the draft is filed, and the research session it draws on |
| `use_evidence` | Default `true`: retrieve supporting material from the corpus first |

An unknown `tone` or `language` is a 422. Values in `inputs` fill the matching top-level fields
(`fir_number`, `police_station` and so on); an explicit top-level field wins.

`fir_date` decides the legal regime. An incident before 1 July 2024 is an IPC / CrPC / Evidence
Act matter and keeps those citations; one on or after is BNS / BNSS / BSA.

Generation is refused with 503 `llm_disabled` when `ENABLE_LLM` is false.

### What comes back

| Key | Contents |
|---|---|
| `artifact` | The stored draft. Its `content` is HTML. |
| `template_match` | The resolved key, its title, the confidence and the method |
| `taxonomy`, `legal_regime` | Family, class, type and variant; `CURRENT`, `LEGACY`, `MIXED` or `UNKNOWN` |
| `statutory_validation` | Every statutory reference found, and what was concluded about it |
| `validation.completeness` | Missing or empty mandatory sections; a draft headed for the wrong forum |
| `format_match` | The format profile resolved, and its confidence |
| `evidence` | The corpus material retrieved |
| `verification_note` | A one-paragraph summary of the above |

The artifact is created once, after the whole draft has arrived and been checked.

### Streaming

The stream emits `stage`, `token`, `done` and `error` events. The first `stage` frame carries the
`job_id`. Tokens are provisional: they are not saved, and a stream that is stopped or dropped
creates no artifact. Stop a generation with `POST /jobs/{job_uid}/cancel`. If the model fails
mid-stream, the stream ends in `error` and nothing is created.

---

## Statutory references are flagged, never rewritten

`statutory.py` reads the generated text and reports. It contains no function that returns modified
draft text.

Each reference gets a state: `VERIFIED_MATCH`, `MISMATCH`, `POSSIBLE_MISMATCH`,
`LEGACY_REFERENCE`, `UNKNOWN` or `REQUIRES_LAWYER_REVIEW`, with a confidence. A legacy reference is
not an error when the regime is legacy. A section that is not in the mapping table is `UNKNOWN`; it
is never guessed.

No mapping in the table is marked verified, because no official source has been checked into this
repository. Confidence is therefore capped at medium, and every correction is phrased as a
suggestion.

A suggestion reaches the Insights panel as a card with the original and a replacement. Pressing
Apply is the lawyer's approval, and `POST /drafting/statutory/{artifact_uid}/decision` records
`ACCEPTED` or `REJECTED`. Validation runs again after every refine.

---

## Format

`format_spec.py` resolves how a document should be presented: page size, margins, typography. It
never changes what the document says.

There is exactly one profile, `GENERIC_INDIA_v2026`, carrying the app's house typography. No
court-specific profile exists, because none has been verified against a court's published rules.
Every resolution therefore reports low confidence, and the response carries this warning:

> No current court-specific prescribed format was located. Draft generated using the applicable
> general procedural structure; registry-specific requirements should be verified.

`JURISDICTION_RULES` in the registry are drafting hints passed to the model, not a format
specification.

---

## After generation

| Route | What it does |
|---|---|
| `POST /drafting/analyze` | Rules-based review, no model: missing or empty sections, unreferenced annexures, leftover placeholders, the stored statutory findings, reporter citations the corpus does not hold, and wording that says the draft has been signed, sealed, certified or filed. Matches document structure, not the template's section labels. |
| `POST /drafting/review/stream` | Model review, streamed finding by finding. A finding without a usable replacement or a quoted passage that exists in the draft is discarded. |
| `POST /drafting/refine`, `POST /drafting/refine/stream` | Apply an instruction to a draft. |
| `POST /drafting/export-pdf` | Render a PDF. Answers with a soft failure when WeasyPrint is not installed. |
| `GET /artifacts/{uid}/export/{fmt}` | Markdown, text or DOCX, projected from the stored HTML. For `docx`, `?fidelity=auto\|house\|original` chooses whether to patch the package the draft was imported from or build a fresh one from the format profile; the route taken comes back in `X-Madhav-Fidelity`. |
| `POST /artifacts/import-docx` | Open a Word file into a draft: its body becomes canonical HTML, its page setup becomes a profile, and everything that could not be modelled is reported rather than dropped. |
| `GET`, `PUT /artifacts/{uid}/format` | The document's resolved formatting, and its own overrides. |
| `GET /artifacts/{uid}/authorities` | The table of authorities, read out of the draft's own text. |
| `/format-profiles/…` | The format ladder: the vocabulary, a resolution, and a firm's templates uploaded as `.docx`. |

Each of those has a matter mirror under `/casespace/{uid}/drafts/…`, because the Word engine runs in
both drafting modes and neither is a special case of the other.
| `PATCH /artifacts/{uid}` | Save an edit. Send the `content_version` the editor loaded as `base_version`; if someone else has saved since, the answer is `409 edit_conflict` and nothing is overwritten. |
| `GET /artifacts/{uid}/versions`, `POST /artifacts/{uid}/revert` | Restore points. A revert snapshots the current state first, so it can itself be undone. |
| `GET /drafting/templates`, `GET /drafting/templates/{key}` | The registry |
| `GET /drafting/prefill/{identifier}` | Pre-fill form fields from a corpus case |

Every export, in every format, carries one sentence, defined once in `content.py`: "This draft
requires review by a qualified advocate before filing." In a PDF and a DOCX it is the page footer;
in Markdown and text it is the last line.

**An authority finding is narrow.** Each reporter citation in the draft is looked up in the corpus,
and the ones that are not there are listed. The corpus is not every reporter, so "not found here"
is a reason to open the report, not a verdict that the authority is false. If the corpus cannot be
asked, the finding says nothing rather than guess.

The draft's metadata records a content hash of the templates, the statutory tables, the drafting
rules and the citation verifier that shaped and judged it (`orchestration/versions.py`
`rule_versions`), beside the model that wrote it.

### Refine reports what actually happened

A refine answers with `status` (`changed`, `no_change` or `failed`), the measured `changes`, the
`affected_sections`, a `summary` built from those measurements, and a `drift` report.

- The scope of an edit is taken from what the instruction names: a placeholder, a quoted phrase, a
  paragraph number or a section. An instruction that names nothing is a document-wide edit.
- Simple substitutions (`[X] - value`, `replace "A" with "B"`, `set the address to ...`) are
  applied without the model.
- A change to a provision, citation, date, amount, party designation or FIR particular that the
  instruction did not name is reported separately and prominently.
- A no-op writes nothing: no new version, no row.
- A refine computed against a draft that was edited meanwhile ends `stale_input` rather than
  overwriting the edit.

---

## Before filing

A generated draft is a starting point. Before it goes to a court:

1. **Fill every placeholder.** The prompt asks for a bracketed placeholder wherever a value was not
   supplied (`[CASE_NO]`, `[DATE]`, `[ADDRESS]`). The analyzer lists the ones that remain.
2. **Resolve every statutory flag.** Accept or reject each suggestion, and check anything `UNKNOWN`
   yourself.
3. **Verify every authority.** Citations come from the brief and from retrieval. Confirm each one
   exists, says what the draft says it does, and is still good law.
4. **Check the particulars** against the source documents: party names, dates, FIR and case
   numbers, amounts.
5. **Check the forum's own requirements.** No court-specific format or filing rule is built in:
   page limits, fonts, indexes, court fees, number of copies and verification requirements are the
   registry's, and they change.
6. **Have a qualified lawyer review it.**

Output in languages other than English should be read by someone fluent in that language's legal
register before use.

---

## Model settings

Generation goes through `llm/adapter.py` and the request manager like every other model call:
`LLM_TEMPERATURE` (default 0.2) and `LLM_NUM_PREDICT_DRAFTING` (default 2200). A user's generation
takes priority over background work.

## Not built

- Court-specific format profiles, and deterministic rendering from them
- The filing layer: indexes, court fees, lists of documents to accompany a filing
- Overlays for special statutes
