# Feature review

Copy this into the pull request or the design note for any feature that stores, shows, sends or deletes
data. The fifteen questions are the risk register's (its section 51). The second column says where the
answer has to end up, so that a review changes a record and not only a conversation.

A one-line answer is fine. "No" is an answer. A blank is not.

**Feature:**
**Author:**
**Reviewed by:**
**Date:**

| # | Question | Answer | If the answer is not "nothing" or "no" |
|---|---|---|---|
| 1 | What data does it collect? | | Add or change the store's line in `data_map.json`. A new table without one fails `compliance_check.py`. |
| 2 | Why is it needed? | | The purpose goes in the same line. If there is no purpose, do not collect it. |
| 3 | Who can access it? | | An action in `authz/engine.py`, and the same rule in `scope_sql` for lists. A case in `authz_engine_check.py`. |
| 4 | Where is it stored? | | A table in `schema/`, or a path under `STORAGE_DIR`. Never the browser, never a log. |
| 5 | Which external vendors see it? | | A line in `processors.json`. Case content to an outside model goes through `llm/governance.py` and nowhere else. |
| 6 | How long is it retained? | | A row in `retention_matrix.md`. If it should expire, a step in `orchestration/maintenance.py` and a platform setting for the window. |
| 7 | How is it deleted? | | If it belongs to a matter, document, draft, session or calendar entry, it must be removed by `retention/deletion.py` when its parent is purged. A case in `deletion_graph_check.py`. |
| 8 | What happens if it is compromised? | | Which playbook in `incident/playbooks.md` covers it, and which switch stops it. If none does, add one. |
| 9 | Can an LLM act on it? | | The model has no tools today. Giving it one wakes the AGENT controls in the register; do not do it inside another change. |
| 10 | Can the feature cross a tenant/matter boundary? | | It must not. A two-workspace case in the feature's suite, and `authz_leakage_check.py` still green. |
| 11 | Does it change public/user-generated content? | | Nothing is public today. Making anything public wakes the PUB controls. |
| 12 | Does it change payment behavior? | | Prices and limits come from the server's catalogue; access never follows a client's report of payment. `billing_check.py`, `entitlements_check.py`. |
| 13 | Does it create a new legal/corpus data source? | | A row in `corpus_sources.md`, filled in before the source is used. |
| 14 | Does it require a new OAuth scope? | | There is no OAuth integration today. Adding one wakes the OAUTH controls. |
| 15 | Does it change a customer's contractual security obligations? | | Tell whoever holds the contract. Nothing in the code can answer this. |

## Also check

- Does any new text shown to a user make a claim? See `claims_register.md`; `contract-check.mjs` has the
  list of words that fail.
- Does a new request body accept only the fields it names? Use `security.models.StrictModel`.
- Does a new error path return the exception's text? Use `security.errors.public_error`.
- Does a new log line include what a user typed, a title, an address or a token? `logging_check.py`.
- Does a control's entry in `overrides.json` need to change?

Then `definition_of_done.md`.
