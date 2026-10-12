# Definition of done

The risk register's rule (its final part, section 9): a security-sensitive feature is not done merely
when the frontend works. Its fifteen items are below, each with what "done" means in this codebase.

An item that does not apply is answered "not applicable, because …", not left out.

| Register item | Done here means |
|---|---|
| Data classified | Every new store has a line in `data_map.json` saying what it holds and how sensitive it is. |
| Purpose identified | The same line says why. |
| Authorization designed | The decision is made by `authz/engine.py`. No router decides access itself, and nothing trusts what the frontend sends about role, plan or ownership. |
| Tenant boundary tested | A suite proves a second workspace gets nothing: not the item, not its count, not a different error. Lists use `scope_sql`, and it agrees with `authorize` row for row. |
| Logging reviewed | No user text, title, address, token or exception text in a log line. `logging_check.py` is green. |
| Retention defined | A row in `retention_matrix.md`, or the words "kept until deleted". |
| Deletion defined | Purging the parent removes it, and `deletion_graph_check.py` has a case for it. A legal hold still blocks. |
| Vendor flow reviewed | Nothing new leaves the process, or `processors.json` says what does and to whom. |
| AI flow reviewed | Text from a document, a judgment or a draft reaches a prompt only inside a fenced block (`llm/prompt_safety.py`). A matter's content (its documents' text, its recorded facts) reaches a prompt only as a context pack assembled through a matter scope (`casespace/scope.py`, `casespace/context.py`), in an operation that declares `matter_content` and has an `authorize` hook; nothing else reads a matter's tables for a model, and `authz_leakage_check.py` and `casespace_policy_check.py` are green. Output that names an authority is checked (`rag/citation_verifier.py`). |
| Export behavior reviewed | An export applies the same authorization as the screen, and a draft's export carries the review notice. |
| Error handling reviewed | Failures answer with a generic message and a reference (`security/errors.py`). A refusal for "not yours" is indistinguishable from "not there". |
| Security tests added | A `*_check.py` suite, or cases in an existing one, run by `run_battery.py`. It cleans up after itself and asserts nothing is left. |
| Abuse cases tested | The suite includes the hostile inputs, not only the intended ones: another workspace's id, an unknown field, an oversized or mislabelled file, a replayed request. |
| Documentation updated | `Backend/README.md` or `Frontend/CLAUDE.md` for behaviour; `overrides.json` for any control whose state changed, then `build_register.py`. |
| Legal applicability reviewed if uncertain | Asked of a person, and the answer recorded in `regulatory_watch.md`. Code is never the place a question of law is settled. |

## Before handing a change over

    python Backend/scratchpad/run_battery.py
    python Backend/scratchpad/compliance_check.py
    python Backend/scripts/check_secrets.py

and, for the frontend, the browser suites before `next build`, never after.
