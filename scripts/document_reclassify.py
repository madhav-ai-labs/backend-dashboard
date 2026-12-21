"""What the corrected classifier would make of documents already uploaded. Dry run unless --apply.

    python Backend/scripts/document_reclassify.py                  # report only
    python Backend/scripts/document_reclassify.py --matter <uid>   # one matter
    python Backend/scripts/document_reclassify.py --apply          # write the new types

`documents/classifier.py` was corrected on 19 December 2026: `affidavit` and
`petition` were tested before `court_order`, and `petition` matched a bare
`\\bapplication\\b`, which is on the first page of most orders. A filed Special
Leave Petition on this database was classified `affidavit` as a result.

The fix applies at upload (`documents/service.py`), so **a document already
stored keeps the type the old rules gave it**. This script says what the new
rules would make of each one, and what that would change downstream — because
the type is not cosmetic: `casespace/hearings.py::order_from_document` returns on
its first line unless the type is an order, so a misfiled order produced no
court-order record at all, silently.

Four things worth knowing before reading the output:

1. **A type a lawyer set is never touched**, by this script or by anything else.
   `documents/service.py` keeps it on every re-read, keyed on
   `metadata.details.type_set_by`, and such a document is reported under
   `lawyer-set` and excluded from every proposed change. Rewriting a lawyer's
   own answer is the one thing a historical correction must not do.
2. **It reports what the order writer would do, not just the label.** A type
   change only matters where it changes an outcome, so each row says whether an
   order record is already recorded against that document and whether the new
   type would make one eligible. A label that changes nothing is reported as
   such rather than counted as a win.
3. **`--apply` writes `workspace_documents.document_type` and nothing else.** It
   does not create records, re-read text, re-chunk, or re-run extraction: an
   order record for a newly eligible document is written by the ordinary reading
   path, which is the only place that has the passages. The script prints which
   documents would want a re-read and leaves that to the operator.
4. **It is safe to run twice.** The second run proposes nothing, because the
   stored type already equals what the rules say.

⚠️ **This script never writes `legal_cases`** and never touches the corpus. It
reads `workspace_documents` and, with `--apply`, writes one column of it.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from typing import Any

sys.path.insert(0, r"E:\madhav-ai")

from Backend.db import db_cursor, fetch_all, init_pool  # noqa: E402
from Backend.documents.classifier import classify_document, reads_as_order, ORDER_TYPES  # noqa: E402

#: How much of the body the classifier itself looks at, so the evidence quoted
#: in the report is the evidence the decision was made on.
HEAD = 2000


def _rows(matter_uid: str | None) -> list[dict[str, Any]]:
    sql = """
        SELECT d.id, d.document_uid::text AS document_uid, d.file_name, d.document_type,
               d.extracted_text, d.metadata, m.matter_uid::text AS matter_uid, m.title AS matter_title,
               (SELECT count(*) FROM matter_records r
                 WHERE r.document_id = d.id AND r.kind = 'order' AND r.standing = 'current') AS orders
          FROM workspace_documents d
          JOIN workspace_matters m ON m.id = d.matter_id
         WHERE d.is_deleted = false
    """
    params: list[Any] = []
    if matter_uid:
        sql += " AND m.matter_uid::text = %s"
        params.append(matter_uid)
    return fetch_all(sql + " ORDER BY d.id", params)


def assess(row: dict[str, Any]) -> dict[str, Any]:
    """What the current rules make of one stored document."""
    text = row.get("extracted_text") or ""
    details = (row.get("metadata") or {}).get("details") or {}
    by_lawyer = bool(details.get("type_set_by"))
    stored = row.get("document_type") or "document"
    proposed = classify_document(row["file_name"], text)
    # The order writer's own second question, asked the same way it asks it.
    opening_reads_as_order = reads_as_order(text)
    was_eligible = stored in ORDER_TYPES
    now_eligible = proposed in ORDER_TYPES or opening_reads_as_order
    return {
        **{k: row[k] for k in ("id", "document_uid", "file_name", "matter_uid", "matter_title")},
        "stored": stored,
        "proposed": proposed,
        "by_lawyer": by_lawyer,
        "changes": proposed != stored and not by_lawyer,
        "orders_recorded": int(row["orders"] or 0),
        "opening_reads_as_order": opening_reads_as_order,
        "was_eligible": was_eligible,
        "now_eligible": now_eligible,
        # The whole point of the exercise: a document that could not produce an
        # order record before and can now, with none already recorded.
        "order_newly_possible": now_eligible and not was_eligible and int(row["orders"] or 0) == 0,
        "has_text": bool(text.strip()),
    }


def apply_changes(entries: list[dict[str, Any]]) -> int:
    written = 0
    with db_cursor(commit=True) as cur:
        for e in entries:
            if not e["changes"]:
                continue
            cur.execute(
                "UPDATE workspace_documents SET document_type = %s, updated_at = NOW() "
                "WHERE id = %s AND is_deleted = false",
                [e["proposed"], e["id"]],
            )
            written += cur.rowcount
    return written


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matter", help="only this matter's documents")
    parser.add_argument("--apply", action="store_true", help="write the proposed types")
    args = parser.parse_args()

    init_pool()
    rows = _rows(args.matter)
    if not rows:
        print("No stored documents to assess.")
        sys.stdout.flush()
        return 0

    entries = [assess(r) for r in rows]
    changed = [e for e in entries if e["changes"]]
    lawyer_set = [e for e in entries if e["by_lawyer"]]
    newly = [e for e in entries if e["order_newly_possible"]]
    no_text = [e for e in entries if not e["has_text"]]

    print(f"{len(entries)} document(s) assessed\n")
    for e in entries:
        mark = "CHANGE" if e["changes"] else ("lawyer-set" if e["by_lawyer"] else "same")
        print(f"  [{mark:>10}] {e['file_name'][:44]:46} {e['stored']:14} -> {e['proposed']}")
        if e["order_newly_possible"]:
            why = "its own opening reads as an order" if e["opening_reads_as_order"] else "the new type is an order"
            print(f"               an order record becomes possible ({why}); none recorded today")
        elif e["changes"] and e["was_eligible"] and not e["now_eligible"]:
            print(f"               ⚠ was order-eligible and would no longer be "
                  f"({e['orders_recorded']} order record(s) already recorded)")

    print("\n" + "-" * 70)
    transitions = Counter(f"{e['stored']} -> {e['proposed']}" for e in changed)
    if transitions:
        print("  proposed transitions")
        for t, n in sorted(transitions.items(), key=lambda kv: -kv[1]):
            print(f"    {t:34} {n}")
    else:
        print("  no type would change")
    print(f"\n  {'would change':26} {len(changed)}")
    print(f"  {'left alone (lawyer-set)':26} {len(lawyer_set)}")
    print(f"  {'order newly possible':26} {len(newly)}")
    print(f"  {'no extracted text':26} {len(no_text)}")

    if newly:
        print("\n  A newly eligible document needs its reading run again before an order")
        print("  record appears — this script changes the type and writes nothing else:")
        for e in newly:
            print(f"    {e['document_uid']}  {e['file_name'][:52]}")

    if not args.apply:
        print("\nDry run. Nothing was written. Re-run with --apply to store the proposed types.")
        sys.stdout.flush()
        return 0

    written = apply_changes(entries)
    print(f"\n{written} document type(s) updated. No records were created.")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
