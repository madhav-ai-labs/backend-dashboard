"""Seed one matter with research a lawyer has already done, so the exits out of
research have something to carry.

Why this exists
---------------
`matter_research_items` and `matter_research_questions` are **empty on this
database**, and there are no `argument` records either: the two research suites
build fixtures through `authz_fixture` and purge them, so nothing survives a
run. Without a seed every screen that reads saved research renders its empty
state, and a browser suite asserting on them asserts nothing.

What it writes, and what it deliberately does not
-------------------------------------------------
Through the research module's **own writers** (`questions.create`,
`questions.set_conclusion`, `items.save`) rather than raw inserts, so the state
machine, the verification pass and the audit trail all apply exactly as they do
for a lawyer:

* one **question**, with a provisional conclusion;
* several **saved authorities** over real corpus judgments, spanning stances,
  one of them carrying a passage quoted verbatim from the judgment's own
  paragraph so its `passage` part verifies;
* one **`argument` record**, because `toArgument` needs something to link to
  and `matter_records` holds no argument on any matter.

⚠️ **Every saved authority comes out verification-incomplete, and that is
correct rather than a defect in the seed.** `items.verify` requires
`treatment == "checked"` for `complete`, and treatment is `not_checked` until
somebody reads the judgments citing it. So the gate (`409
verification_required`) fires for essentially any freshly saved authority —
which is the real default, not an edge case, and is exactly what the exits must
be tested against.

It writes nothing to `legal_cases` or `legal_paragraphs`; it only reads them to
find judgments that actually exist on this deployment, so the seed works
against any corpus rather than naming case uids that may not be here.

Usage
-----
    .venv/Scripts/python.exe scratchpad/casespace_research_seed.py [--matter UID]
    .venv/Scripts/python.exe scratchpad/casespace_research_seed.py purge [--matter UID]

Idempotent: everything it writes carries `MARKER`, and a second seed reports
what was already there instead of duplicating it.

⚠️ **Purge and re-seed between browser suites.** A suite that drives an exit
*acknowledges* the unverified authority, so the next run finds it already
acknowledged and fails assertions against correct code — the same trap
`client_comms_seed.py` carries.

⚠️ **Purge before running the backend suites, and this is not optional.**
Measured 15 Dec 2026: with this seed in place `casespace_research_check` reports
**2 FAILED of 104** — "a further page is the same ranked list, not another
search" and "the question's workspace groups what was saved by the lawyer's own
marking, and shows what was set aside". Purge and the same suite is **ALL PASS
(104)** with no other change. Those two read the research tables without scoping
every assertion to their own fixture, so rows this seed added are counted as the
fixture's. Nothing is wrong with either the suite or the seed; they simply cannot
both be on the database at once, which is the house rule (`../CLAUDE.md`:
"Backend suites run one at a time, with nothing else touching the DB") showing up
in a new place. **A `run_battery.py` run with this seeded reports two failures
that are not named in `CLAUDE.md` and are not regressions.**

⚠️ **Treatment is corpus-wide and purge cannot undo it.** See `_corpus()`:
once the judgments citing a case have been read, that authority verifies
`complete` for **every** matter and the gate stops firing for it, so the seed
picks only cases nothing has read yet. Running `treatment.check` by hand on a
seeded authority therefore spends it for good; re-seed afterwards and a fresh
case is chosen.
"""

from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))

from Backend.authz import resources as res  # noqa: E402
from Backend.authz.principal import user_principal  # noqa: E402
from Backend.casespace import records  # noqa: E402
from Backend.casespace.research import items, questions  # noqa: E402
from Backend.db import db_cursor, execute, fetch_all, fetch_one  # noqa: E402

#: Stamped on everything this script writes, and the only thing `purge` matches
#: on. A tag rather than a title, so the words a reader sees stay natural.
MARKER = "casespace-research-seed"

#: The matter the seed targets by default: "Sameer vs. State Of Kerala", owned
#: by the personal workspace of `test@madhav.example` (the account in
#: `DEV_ACCOUNTS.md`), so a browser suite can sign in and act on it. It also
#: holds 55 records and no authority, so a record the exits create is visible
#: against real data rather than alone on an empty screen.
DEFAULT_MATTER = "0011877e-bd98-454f-90bd-95631c7b1d36"

QUESTION = "Whether the delay in sending the FIR to the Magistrate is by itself fatal to the prosecution"

CONCLUSION = (
    "The delay is a circumstance to be weighed, not a ground of acquittal on its own. "
    "It matters where it is unexplained and where the record shows the first information "
    "could have been shaped in the interval."
)

#: `(stance, the proposition the lawyer wrote for it)`. The proposition is the
#: lawyer's own words about the judgment, never Madhav's: `for_draft` carries it
#: beside the citation, and nothing Madhav wrote is carried as if the judgment
#: said it.
PROPOSITIONS: tuple[tuple[str, str], ...] = (
    ("supporting", "Delay in despatch, standing alone, does not vitiate the trial where the explanation is on record."),
    ("opposing", "Where the despatch is unexplained and the witnesses are related, the first information loses its value."),
    ("neutral", "Sets out what the Magistrate's endorsement is evidence of, without deciding the effect of delay."),
)

ARGUMENT_TITLE = "The delay in despatch is explained on the record"
ARGUMENT_DEDUPE = f"{MARKER}:argument"


# ---------------------------------------------------------------------------
# Context
# ---------------------------------------------------------------------------

def _matter(matter_uid: str) -> dict:
    row = fetch_one(
        """
        SELECT m.id, m.matter_uid::text AS uid, m.title, m.organization_id, o.owner_user_id, u.email
          FROM workspace_matters m
          JOIN organizations o ON o.id = m.organization_id
          LEFT JOIN app_users u ON u.id = o.owner_user_id
         WHERE m.matter_uid = %s
        """,
        [matter_uid],
    )
    if row is None:
        raise SystemExit(f"No matter {matter_uid} on this database.")
    if not row.get("owner_user_id"):
        raise SystemExit(f"Matter {matter_uid} has no owner to act as.")
    return row


def _corpus(limit: int) -> list[dict]:
    """Real judgments from this deployment's own corpus.

    Read-only, and chosen at runtime rather than written into this file: a
    hardcoded case uid is a seed that works on one machine. Prefers judgments
    with paragraphs, so one of them can carry a passage that verifies.
    """
    return fetch_all(
        """
        SELECT c.case_uid::text AS case_uid, c.case_title, c.primary_citation, c.judgment_year
          FROM legal_cases c
         WHERE c.primary_citation IS NOT NULL
           AND c.case_title IS NOT NULL
           AND EXISTS (SELECT 1 FROM legal_paragraphs p WHERE p.case_uid = c.case_uid)
           -- ⚠️ **Treatment is corpus-wide, not a matter’s.**
           -- `authority_treatment_checks` is keyed on `cited_case_uid` alone, so
           -- once anybody has read the judgments citing a case it stays read for
           -- every matter — and `items.verify` then reports that authority
           -- `complete`, which is precisely when the gate stops firing. A seed
           -- whose whole job is to make the gate reachable therefore has to
           -- avoid cases that have already been read. Purging cannot undo it:
           -- those rows are a real shared reading, not this seed’s data.
           AND NOT EXISTS (SELECT 1 FROM authority_treatment_checks t WHERE t.cited_case_uid = c.case_uid)
         -- ⚠️ `case_uid` is the tiebreak, and it is what makes this seed
         -- idempotent. Thousands of judgments share a year, so ordering by the
         -- year alone returns a different set each run: the second seed then
         -- paired a stance with a judgment it had not seen and saved a fourth
         -- authority while reporting the other three as already there.
         ORDER BY c.judgment_year DESC, c.case_uid
         LIMIT %s
        """,
        [limit],
    )


def _a_paragraph(case_uid: str) -> dict | None:
    """One of a judgment's own paragraphs, long enough to quote.

    `items.verify` checks the *middle* of a saved passage against the
    paragraph's words, so a quote has to be the judgment's own text and not a
    paraphrase — which is the whole point of the check.
    """
    return fetch_one(
        """
        SELECT paragraph_number, para_text
          FROM legal_paragraphs
         WHERE case_uid = %s AND length(para_text) BETWEEN 200 AND 1200
         ORDER BY paragraph_number
         LIMIT 1
        """,
        [case_uid],
    )


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

def seed(matter_uid: str) -> dict:
    m = _matter(matter_uid)
    p = user_principal(int(m["owner_user_id"]), int(m["organization_id"]))
    out: dict = {"matter": m["uid"], "title": m["title"], "acting_as": m["email"],
                 "question": None, "authorities": [], "argument": None, "already_there": []}

    # --- the question, and the position written against it ------------------
    existing = fetch_one(
        "SELECT question_uid::text AS uid FROM matter_research_questions WHERE matter_id = %s AND question = %s",
        [m["id"], QUESTION],
    )
    if existing:
        out["question"] = existing["uid"]
        out["already_there"].append("question")
    else:
        q = questions.create(matter_uid, QUESTION, priority="high", who=p)
        out["question"] = q["question_uid"]
        # Provisional, not adopted: a working position anyone on the matter can
        # see is not a settled one, and the screen says which it is.
        questions.set_conclusion(matter_uid, q["question_uid"], CONCLUSION, adopt=False, who=p)

    # --- the saved authorities ----------------------------------------------
    have = {
        r["case_uid"]
        for r in fetch_all(
            # `tags` is `text[]`, not jsonb, so this is `= ANY` and not the `?`
            # operator a jsonb column would take.
            "SELECT case_uid::text AS case_uid FROM matter_research_items WHERE matter_id = %s AND %s = ANY(tags)",
            [m["id"], MARKER],
        )
        if r["case_uid"]
    }
    cases = _corpus(len(PROPOSITIONS))
    if len(cases) < len(PROPOSITIONS):
        raise SystemExit(f"This corpus offers only {len(cases)} usable judgments; the seed needs {len(PROPOSITIONS)}.")

    for (stance, proposition), case in zip(PROPOSITIONS, cases):
        if case["case_uid"] in have:
            out["already_there"].append(f"authority {case['case_uid'][:8]}")
            continue
        passage = paragraph = None
        if stance == "supporting":
            # One authority quotes the judgment verbatim, so its `passage` part
            # verifies and the screen has a real `Passage` to render. The rest
            # carry only a proposition, which is the commoner shape.
            para = _a_paragraph(case["case_uid"])
            if para:
                passage = " ".join(str(para["para_text"]).split())[:400]
                paragraph = int(para["paragraph_number"])
        item = items.save(
            matter_uid, "authority", case_uid=case["case_uid"], proposition=proposition,
            stance=stance, passage=passage, paragraph_number=paragraph,
            tags=[MARKER], question_uid=out["question"], visibility="matter", who=p,
        )
        out["authorities"].append({
            "item_uid": item["item_uid"], "case_uid": case["case_uid"], "stance": stance,
            "title": (str(case["case_title"]) or "")[:60],
            # The honest headline for a suite to read: the gate turns on this.
            "verification_complete": bool((item.get("verification") or {}).get("complete")),
        })

    # --- an argument for `toArgument` to link to ----------------------------
    matter = res.matter(matter_uid)
    with db_cursor(commit=True) as cur:
        row = records.insert(
            cur, matter, "argument", ARGUMENT_TITLE,
            body="The despatch was delayed by the station's own record of movement, which is on the file.",
            status="user_provided", origin="seed", method="user",
            source_type="note", source_label="Seeded for the research exits",
            dedupe_key=ARGUMENT_DEDUPE, actor=None,
        )
    if row is None:
        out["already_there"].append("argument")
        existing_arg = fetch_one(
            "SELECT record_uid::text AS uid FROM matter_records WHERE matter_id = %s AND dedupe_key = %s",
            [m["id"], ARGUMENT_DEDUPE],
        )
        out["argument"] = (existing_arg or {}).get("uid")
    else:
        out["argument"] = row["record_uid"]

    return out


def purge(matter_uid: str) -> dict:
    m = _matter(matter_uid)
    # `RETURNING` is how many rows went: `execute` fetches nothing without it,
    # so a purge reporting `null` cannot be told from one that deleted nothing.
    def gone(sql: str, params: list) -> int:
        return len(execute(sql, params) or [])

    # ⚠️ **What the exits derived goes too, and it carries no marker of its
    # own.** `transfer.to_argument` writes an authority record with
    # `origin="research"` and `source_uid` = the saved item’s uid
    # (`transfer.py:85`). Leaving those behind means a suite's second run starts
    # with the record its first run created, so the "0 → 1" assertion that is
    # the whole point of the exit passes before anything is clicked. Read the
    # item uids *before* deleting the items, or there is nothing left to match.
    derived_from = [
        r["item_uid"]
        for r in fetch_all(
            "SELECT item_uid::text AS item_uid FROM matter_research_items "
            " WHERE matter_id = %s AND %s = ANY(tags)",
            [m["id"], MARKER],
        )
    ]
    derived_gone = gone(
        "DELETE FROM matter_records WHERE matter_id = %s AND origin = 'research' "
        "  AND source_uid::text = ANY(%s) RETURNING id",
        [m["id"], derived_from],
    ) if derived_from else 0

    items_gone = gone(
        "DELETE FROM matter_research_items WHERE matter_id = %s AND %s = ANY(tags) RETURNING id",
        [m["id"], MARKER],
    )
    # The question's versions and events go with it by foreign key; deleting the
    # question last means nothing is orphaned if this stops half way.
    qs_gone = gone(
        "DELETE FROM matter_research_questions WHERE matter_id = %s AND question = %s RETURNING id",
        [m["id"], QUESTION],
    )
    recs_gone = gone(
        "DELETE FROM matter_records WHERE matter_id = %s AND dedupe_key = %s RETURNING id",
        [m["id"], ARGUMENT_DEDUPE],
    )
    return {"matter": m["uid"], "saved_items": items_gone, "questions": qs_gone,
            "argument_records": recs_gone, "records_the_exits_made": derived_gone}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("action", nargs="?", default="seed", choices=("seed", "purge"))
    ap.add_argument("--matter", default=DEFAULT_MATTER, help="matter uid (default: the test advocate's matter)")
    args = ap.parse_args()

    result = purge(args.matter) if args.action == "purge" else seed(args.matter)
    print(json.dumps(result, indent=1, default=str))
    if args.action == "seed":
        incomplete = [a for a in result["authorities"] if not a["verification_complete"]]
        if incomplete:
            # Say it plainly, so nobody reads it as the seed having failed.
            print(f"\n{len(incomplete)} of {len(result['authorities'])} saved authorities are verification-incomplete.")
            print("Expected: treatment is unread until somebody reads the citing judgments, so the gate will fire.")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
