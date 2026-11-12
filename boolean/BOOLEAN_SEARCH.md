# Boolean Search

`POST /boolean/search` runs one boolean expression over the corpus: case metadata and paragraph
text together. It is deliberately small. A query is compiled into a PostgreSQL `tsquery` by a
parser that emits only sanitized words and five operators, so nothing a user types reaches the
database as SQL or as unvalidated `tsquery` syntax.

Code: `parser.py` (compile), `executor.py` (run), `router.py` (routes).

---

## Grammar

| Syntax | Example | Compiles to |
|---|---|---|
| `AND` | `murder AND intention` | `murder & intention` |
| `OR` | `murder OR homicide` | `murder \| homicide` |
| `NOT` | `murder NOT attempt` | `murder & !attempt` |
| Adjacent terms | `negligence duty` | `negligence & duty` (implicit AND) |
| Quoted phrase | `"natural justice"` | `(natural <-> justice)` |
| Parentheses | `(murder OR homicide) AND intention` | grouped as written |

Operators are case-insensitive. A term keeps only letters, digits and underscore, lowercased, and
any other character is removed, so `section-302` is searched as the single word `section302`.
Quote it (`"section 302"`) to search the two words as a phrase.

### Not supported here

The parser has no proximity operators, wildcards, occurrence counts or field qualifiers. These are
not rejected. They are read as ordinary terms, so the query runs and matches the wrong thing:

| Typed | What happens |
|---|---|
| `arrest W/5 warrant`, `police NEAR/3 custody` | `W/5` becomes the word `w5` and `NEAR/3` the word `near3`, each ANDed in, so the query matches almost nothing |
| `constitu*` | The `*` is stripped; the word `constitu` is searched literally, with no prefix match |
| `court:Supreme` | Becomes the single word `courtsupreme` |
| `atleast3(negligence)` | Becomes the word `atleast3`, then a group |

For proximity (`NEAR/n`, `W/n`, `PRE/n`) and field syntax (`court:`, `year:`, `act:` and the rest)
use `POST /search` or `POST /search/research`, whose query parser implements them. To restrict a
boolean search by court, year, act or section, pass `filters` in the request body.

### Refused queries

These return `results: []` with a message in `warnings`, at HTTP 200, without running the search:

- an empty query
- more than 256 tokens
- an operator where a term is expected (`AND murder`, `murder AND`, `murder AND OR intent`)
- unbalanced parentheses, or `)` directly after an operator
- a term or phrase with no letters or digits
- anything outside the allowed character set after compilation

---

## Request and response

```json
{
  "query": "(\"anticipatory bail\" OR \"section 438\") AND \"reasons recorded\" NOT dismissed",
  "filters": { "court": "Supreme", "year_from": 2010 },
  "limit": 20,
  "offset": 0
}
```

`query` is required, 1 to 2000 characters. `limit` is 1 to 100, default 20. `filters` takes the
same object as `/search`; see the README for its fields.

```json
{
  "query": "...",
  "tsquery": "((anticipatory <-> bail) | (section <-> 438)) & (reasons <-> recorded) & !dismissed",
  "terms": ["anticipatory", "bail", "section", "438", "reasons", "recorded", "dismissed"],
  "total_returned": 20,
  "results": [
    {
      "case_id": 123, "case_uid": "...", "case_title": "...",
      "court_name": "...", "court_code": "...", "judgment_year": 2014,
      "primary_citation": "...", "neutral_citation": "...",
      "petitioner": "...", "respondent": "...",
      "acts": [], "sections": [], "judges": [],
      "score": 0.42,
      "match_type": "boolean_paragraph",
      "snippet": "...",
      "paragraph_id": 456, "paragraph_number": 12, "page_number": 4
    }
  ],
  "latency_ms": 1234.5
}
```

`match_type` is `boolean_case` when the expression matched the case's title, parties, summary or
citations, and `boolean_paragraph` when it matched a paragraph. A case can appear more than once:
once for its metadata and once per matching paragraph. `total_returned` is the number of rows in
this page, not the size of the full result set.

A refused or failed query has the same shape with `results: []` and a `warnings` array.

Much of the corpus has no `case_title`. Fall back to petitioner v. respondent, then citation.

---

## How it runs

1. **`parse`** — `to_postgres_tsquery` tokenises the query, checks operator placement and
   parentheses, sanitizes each term, and verifies the compiled string contains only
   `a-z 0-9 _ & | ! ( ) < > -` and spaces.
2. **`searching`** — one statement. A `case_hits` CTE matches the expression against title, parties,
   summary and citations; a `para_hits` CTE matches it against paragraph text; the union is ordered
   by score, then year, and paged. Filters apply to both. The `tsquery` is passed as a parameter to
   `to_tsquery('english', immutable_unaccent(%s))` — the query side is unaccented to match the
   stored vectors, which changes what matches.
3. **`snippets`** — each row's snippet is shortened.

Paragraph hits score `ts_rank_cd` plus a small weight from the paragraph's importance score. Case
hits score `ts_rank_cd` alone.

The search runs as the `search.boolean` operation through the request manager: one heavy database
slot, a statement timeout (`HEAVY_STATEMENT_TIMEOUT_SECONDS`), and admission control that refuses
with a `Retry-After` when no slot will be free soon. It requires an active principal.

That is true **while orchestration is enforced**. With `ORCHESTRATION_ENFORCED=false` the route
calls `perform_boolean_search` directly (`boolean/router.py`), so there is no job, no heavy slot and
no admission control — the rollback path trades those away deliberately.

### Streaming and Stop

`POST /boolean/search/stream` runs the same operation and answers with a server-sent event stream.
Each `stage` frame names the phase and carries the `job_id`. The stream sends no `done` frame and
no results: when it closes, read the result from `GET /jobs/{job_uid}`.

`POST /jobs/{job_uid}/cancel` is honoured at a phase boundary. Because `searching` is a single
statement, a cancel issued during it cannot free the database slot until the statement finishes or
times out. A client should not present Stop on a boolean search as immediate.

### Performance

A single term that most of the corpus contains ("court") takes about 12 seconds; an ordinary query is under a second. Before boolean search matched on the stored, indexed vector columns (9 October 2026) a broad query was measured at about 116 seconds.
All of that is the `searching` statement.

---

## Other files in this folder

`validator.py`, `filters.py`, `ranker.py`, `highlighter.py`, `exceptions.py`, `index_setup.sql` and
`tests/test_boolean.py` belong to an earlier implementation with an AST parser, proximity
operators and KWIC snippets. The live endpoint imports none of them. They are kept in the tree but
describe behaviour the endpoint does not have.
