# Regulatory watch

The record the risk register asks for (its sections 45 and 53): which sources are watched, what was last
read, and what it changed. Nothing in this file states what any law requires. It is a log to be kept by
whoever is responsible for that, and that person is UNASSIGNED.

## Sources

Primary sources first, as the register lists them.

| Source | Where | Reviewed by | Last reviewed | Next review |
|---|---|---|---|---|
| Ministry of Electronics and Information Technology | https://www.meity.gov.in/ | UNASSIGNED | never | UNASSIGNED |
| India Code | https://www.indiacode.nic.in/ | UNASSIGNED | never | UNASSIGNED |
| CERT-In | https://www.cert-in.org.in/ | UNASSIGNED | never | UNASSIGNED |

Also to be watched, because the product depends on them: the terms of every service in
`processors.json` (retention, training on data, subprocessors, region), and the licence of every model
in `model_licences.md`.

## The log

One row per instrument read. Copy the row; do not edit history.

| law_name | source | publication_date | effective_date | reviewed_date | applicability | affected_feature | engineering_control | next_review |
|---|---|---|---|---|---|---|---|---|
| | | | | | | | | |

`applicability` is one of the register's six words: APPLIES NOW, CONDITIONAL, NOT CURRENTLY APPLICABLE,
DRAFT-WATCH, CONTRACTUAL, BEST-PRACTICE. `engineering_control` is a control id from
`CONTROL_REGISTER.md`, so a change in the law leads to a line of code or to a recorded gap.

## Draft material

A draft or a consultation paper is recorded here as DRAFT-WATCH and stays that way until it is notified
and in force. It is never built against as though it were law, and never quoted to a customer as an
obligation. What it is worth doing with a draft: note which part of the product it would touch, and
avoid a design that would make the likely control expensive later.

| Draft | Source | Published | What it would touch | Status |
|---|---|---|---|---|
| | | | | DRAFT-WATCH |

## When to re-read the whole register

The register (section 56) says to reclassify whenever the product adds any of these. Each would make
controls now marked "not applicable" apply.

| If the product adds | Controls that wake up |
|---|---|
| Public or community content | PUB |
| A public-sector customer | GOV |
| Users outside India | INT |
| A new model provider, or switching the external route on | AI-014, RAG-011, SUB, DEL-006 |
| An OAuth or mail integration | OAUTH, AGENT-002 |
| A change to payments | PAY, BILL |
| Public sharing without a recipient | LINK, TEN-004, TEN-005 |
| Filing with a court, or signing | DST-008, SIGN |
| A mobile or desktop client, or offline use | APP, CASE-024 |
| Object storage or a CDN | OBJ, API-004 |
| A shared cache | REDIS |
| A tool or an agent for the model | AGENT, AI-009, AI-010, RAG-013 to RAG-020 |
| Analytics or crash reporting | ANA, CRASH, DP-015 |
| A new category of personal data, or OCR | DP-001, DOC-007 to DOC-009 |
