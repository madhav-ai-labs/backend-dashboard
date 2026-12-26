"""Remove saved research summaries that were found to be wrong. Dry run unless --apply.

    python Backend/scripts/drop_wrong_analyses.py                     # report only
    python Backend/scripts/drop_wrong_analyses.py --apply             # delete them
    python Backend/scripts/drop_wrong_analyses.py --case-uid <uid>    # another judgment

⚠️ **A saved analysis is shared by everyone on the deployment.** `research_analyses`
holds one row per judgment and preset, reused for every reader
(`Backend/research/archive.py`), so one wrong summary is not one reader's
problem — it is the answer the product gives that question until somebody
removes it. That is the whole reason this script exists rather than a note
telling people to ignore a tab.

**What was found, 23 December 2026.** A lawyer opened *Rakesh Kumar Paul v.
State of Assam* (2017) — the leading authority on the question they were
researching — and read a summary, badged as checked, saying the Court
"dismissed both appeals and upheld the High Court's order". **The Court allowed
the petition, set aside the High Court's order and granted default bail**
(paragraphs 49-50, by two to one). The sentence had been drawn from paragraph
31 of Pant J.'s **dissent**. Its other tabs were wrong in the same direction:
Legal Test described the duty to offer free legal aid rather than the test for
the 60/90-day period, and Strategy set out the dissenting view as the Court's.
*Om Prakash @ Baba v. State of Rajasthan* (2009) had its outcome right and its
Citations tab marked one case both "relied on" and "distinguished".

**Why deleting and not correcting.** Nothing here writes an answer by hand — a
summary typed in by a person would be a fourth voice with no provenance, and
`archive.py` would supersede it on the next refresh anyway. Deleting makes the
next reader's request regenerate it.

⛔ **This does not fix the cause, and must not be read as having fixed it.** The
model is handed a dissent's paragraph 31 and the majority's paragraph 50 with
nothing saying which judge wrote either, and paragraph numbers restart with each
judgment, so "Para. 31" names two different paragraphs in that case. Until
passages carry their judge a regenerated summary can be wrong the same way.
What this removes is the *stored* wrong answer being served to everyone.

Touches `research_analyses` only. Never `legal_cases`.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import fetch_all, execute, init_pool  # noqa: E402

#: The two judgments the 23 Dec 2026 reading found wrong, by `case_uid` rather
#: than by title — the titles here carry scanning damage ("8 . 785 RAKESH KUMAR
#: PAUL v. STATE OF ASSAM"), so matching on them is matching on a defect.
WRONG: dict[str, str] = {
    "e0b7e560-081c-53a9-bda9-73107af054d8":
        "Rakesh Kumar Paul v. State of Assam (2017) - outcome stated backwards, "
        "from the dissent",
    "8d157fea-3cb1-5c47-85ea-6eccf344dd68":
        "Om Prakash @ Baba v. State of Rajasthan (2009) - Citations tab marks one "
        "case both relied on and distinguished",
}


def plan(case_uids: list[str]) -> dict:
    rows = fetch_all(
        """
        SELECT a.analysis_uid::text AS uid, a.case_uid::text AS case_uid, a.preset,
               a.status, a.analysis_version, a.verification, a.generated_at
          FROM research_analyses a
         WHERE a.case_uid::text = ANY(%s)
         ORDER BY a.case_uid, a.preset, a.analysis_version
        """,
        [case_uids],
    )
    by_case: dict[str, list[dict]] = {}
    for row in rows:
        by_case.setdefault(row["case_uid"], []).append(row)
    return {
        "judgments": [
            {
                "case_uid": uid,
                "why": WRONG.get(uid, "named on the command line"),
                "rows": len(by_case.get(uid, [])),
                "current": sum(1 for r in by_case.get(uid, []) if r["status"] == "current"),
                "presets": sorted({str(r["preset"]) for r in by_case.get(uid, [])}),
            }
            for uid in case_uids
        ],
        "total_rows": len(rows),
    }


def apply(case_uids: list[str]) -> int:
    # One statement: a half-deleted judgment would serve some wrong tabs and
    # regenerate others, which is harder to reason about than either state.
    #
    # RETURNING is here for the count, and it is not decoration: `db.execute`
    # hands back `None` for a write with no RETURNING clause, so this used to
    # report "Deleted None row(s)." after a delete that had in fact worked --
    # which reads exactly like a delete that did nothing.
    rows = execute(
        "DELETE FROM research_analyses WHERE case_uid::text = ANY(%s) RETURNING analysis_uid",
        [case_uids],
    )
    return len(rows or [])


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--apply", action="store_true",
                        help="delete the rows (default: report only)")
    parser.add_argument("--case-uid", action="append", default=None, metavar="UID",
                        help="a judgment to clear instead of the recorded two; repeatable")
    args = parser.parse_args()

    init_pool()
    case_uids = args.case_uid or sorted(WRONG)
    report = plan(case_uids)
    print(json.dumps(report, indent=2, default=str))

    if report["total_rows"] == 0:
        print("\nNothing saved for those judgments. Already clear.")
        return 0
    if not args.apply:
        print("\nDry run. Re-run with --apply to delete these rows.")
        print("The next reader to open one of these tabs regenerates it.")
        return 0

    deleted = apply(case_uids)
    print(f"\nDeleted {deleted} row(s).")
    print("⚠️ The cause is untouched: passages still do not say which judge wrote them,")
    print("   so a regenerated summary of a split judgment can be wrong the same way.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
