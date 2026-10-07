# Corpus sources

Where the judgments come from, and under what terms they may be used. Risk register: section 7 (IP) and
section E (CORPUS).

**This record is empty, and it cannot be filled from these repositories.** The corpus — `legal_cases`,
`legal_paragraphs`, `legal_semantic_chunks`, `legal_citations` and the tables around them — is built by a
separate project (the "schema-v4" project). This code reads it and never writes `legal_cases`. Nothing
here says where a judgment was collected from, by what method, or with what permission.

Owner: UNASSIGNED. It has to be whoever runs the ingestion.

## What to record, per source

One row for each place judgments are collected from.

| Field | Meaning |
|---|---|
| source | The court, registry, publisher or dataset. |
| what is taken | Judicial text only, or also headnotes, summaries, catchwords, editorial notes. |
| collection method | Official download, API, bulk dataset, scraping, manual upload. |
| terms | The site's or dataset's terms of use, with a link and the date they were read. |
| licence | The licence, if one is stated. |
| commercial use | Permitted, not permitted, not stated. |
| redistribution | Whether the text may be shown to a customer in full. |
| access control | Whether anything was behind a login or a paywall. If so, the basis for taking it. |
| attribution | Any notice that must be kept or shown. |
| reviewed by / on | Who checked the above, and when. |

| source | what is taken | collection method | terms | licence | commercial use | redistribution | access control | attribution | reviewed by / on |
|---|---|---|---|---|---|---|---|---|---|
| | | | | | | | | | |

## Questions the register asks that this code cannot answer

- Is every judgment's source recorded with it? (IP-001, CORPUS-001)
- Is publisher-written material — headnotes, summaries, commentary — kept apart from the court's own
  text, and never shown as the court's? (IP-002, IP-008, IP-009, CORPUS-005, CORPUS-006)
- Was anything taken from a commercial database, or from behind a paywall? (IP-003, CORPUS-009,
  CORPUS-010)
- Is any dataset in use licensed for research only? (IP-007)
- Were downloads checked against a hash? (CORPUS-019)

## What this code does with the corpus

These are facts about this repository, and are in the control register.

- An analysis records which version of a judgment's text it read; if the text changes, the analysis is
  marked stale (`research/source_version.py`).
- Recorded metadata — court, date, parties, citation — is checked against the judgment's own opening and
  closing text, and a correction is proposed for a person to review. Nothing is applied automatically
  (`healing/`).
- A judgment's original citation is kept beside its normalized form (`legal_citations`).
- An AI analysis is shown as an analysis, with the result of its source check and a link to the
  paragraph it rests on. It is never presented as the judgment.

## One gap in this repository

If a judgment had to be removed from the corpus — a licence ending, a takedown — the stored AI analyses
of it (`research_analyses`) would remain, and so would any draft that quoted it. There is no removal
process (CORPUS-020).
