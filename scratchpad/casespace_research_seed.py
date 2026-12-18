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
from Backend.casespace import facts, records  # noqa: E402
from Backend.casespace.research import items, questions  # noqa: E402
from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one  # noqa: E402

#: Stamped on everything this script writes, and the only thing `purge` matches
#: on. A tag rather than a title, so the words a reader sees stay natural.
MARKER = "casespace-research-seed"

#: The provisions this matter is recorded as being about. Real ones: the
#: provision page matches them against `legal_references`, where "Code of
#: Criminal Procedure" reaches 5,777 judgments as a recorded reference and
#: "Section 438 of the Code of Criminal Procedure" 1,448 as a text search --
#: the two *methods* the screen has to keep apart.
PROVISIONS = ("Section 438 of the Code of Criminal Procedure", "Article 21")

#: The matter's own stage and relief.
#:
#: ⚠️ **Recorded for the comparison screen, which is half empty without them.**
#: `compare.table()` builds six rows and three of them -- Stage, Relief sought
#: and Outcome -- can never have a judgment side, because this corpus records
#: none of the three for any judgment. That is the screen's point and it says
#: so. But with the *matter's* side also unrecorded, those rows read "Not
#: recorded for this matter." against "Not recorded in this corpus.", which
#: demonstrates nothing: measured 18 Dec 2026 on the dev matter, only 2 of 6
#: rows had both sides filled. With these two, Stage and Relief show the case
#: the screen exists to render -- recorded on one side, and to be read from the
#: judgment on the other.
STAGE = "Bail application before the Sessions Court"
RELIEF = "Anticipatory bail under Section 438 of the Code of Criminal Procedure"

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

#: A collection holding the saved authorities, because `authority_list` takes a
#: `collection_uid` as well as a `question_uid` and a lawyer groups what one
#: petition will cite — which is not always one question's authorities. Without
#: this the collection screen renders its empty state and the list it can make
#: has nothing in it.
COLLECTION_NAME = "Authorities for the bail petition"
COLLECTION_DESCRIPTION = "What this petition will cite, in the order it will cite them."

#: What `similar` is given to compare with. The dev matter records only its
#: court, and `similar` asks for three key terms before it will look — it
#: refuses with a reason rather than guessing, so the fixture supplies the
#: facts in the general terms the route's own field is for.
SIMILAR_DESCRIPTION = (
    "anticipatory bail where the first information report was despatched to the magistrate "
    "after a delay and the witnesses are related"
)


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
                 "question": None, "authorities": [], "argument": None, "collection": None,
                 "in_collection": 0, "already_there": []}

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

    # --- a collection, for the authority list the petition is filed with -----
    # Idempotent on the name: `create_collection` would happily make a second
    # one called the same thing, and a suite's second run would then assert
    # against whichever the listing happened to return first.
    existing_c = fetch_one(
        "SELECT collection_uid::text AS uid FROM matter_research_collections WHERE matter_id = %s AND name = %s",
        [m["id"], COLLECTION_NAME],
    )
    if existing_c:
        out["collection"] = existing_c["uid"]
        out["already_there"].append("collection")
    else:
        made = items.create_collection(matter_uid, COLLECTION_NAME, description=COLLECTION_DESCRIPTION, who=p)
        out["collection"] = made["collection_uid"]
    # Put every authority the seed holds in it, this run's and any earlier
    # run's: `add_to_collection` ignores one already there, so this converges
    # rather than duplicating.
    in_collection = [
        r["item_uid"]
        for r in fetch_all(
            "SELECT item_uid::text AS item_uid FROM matter_research_items WHERE matter_id = %s AND %s = ANY(tags)",
            [m["id"], MARKER],
        )
    ]
    if in_collection:
        items.add_to_collection(matter_uid, out["collection"], in_collection, who=p)
    out["in_collection"] = len(in_collection)

    # --- two runs, one of each shape the run screen has to tell apart --------
    #
    # `ResearchRunKind` has eleven members and only three of them keep a list of
    # judgments. The screen branches on that, so a fixture needs one of each or
    # half the branch is untested.
    #
    # ⚠️ **`deep` is NOT the cheap way to get the second shape.** `POST
    # /research/deep` answers immediately with status `running` and every step
    # `pending`, which looks inert, and then the whole sequence runs: one call
    # produced a `search`, a `contrary`, four `treatment` runs and a `position`
    # run. Treatment is corpus-wide, keyed on `cited_case_uid` alone, and
    # nothing can undo it, so a fixture that starts a deep run is a fixture that
    # permanently reads treatment for whatever its search happened to find.
    # Never do it here.
    #
    # ⚠️ **This comment blamed the orchestration workers being disabled for not
    # holding. That was wrong** (corrected 18 Dec 2026). `casespace.research.deep`
    # is `ExecutionMode.DETACHED`, and a detached job is executed only by the
    # pool, so with the workers off it stays queued. The run that cascaded was
    # taken by pool worker `LenovoLegion5iPro:13264:orch-ai-2`, so the workers
    # were on at their default of `True`. What misleads is that
    # `casespace.research.search` and `...research.position` are **attached**
    # and run on the request's own thread whatever the pool is doing.
    runs_made = []
    q_id = fetch_one(
        "SELECT id FROM matter_research_questions WHERE matter_id = %s AND question = %s", [m["id"], QUESTION]
    )
    question_id = (q_id or {}).get("id")

    # (a) `similar` — a real run through the module's own writer. It keeps
    #     ranked judgments, and it needs no model: it builds its plan by hand
    #     and ranks with `research_search._rank`. `describe` is required
    #     because a matter recording only its court does not give the three key
    #     terms `similar` asks for, and it says so rather than guessing.
    if not fetch_one("SELECT id FROM matter_research_runs WHERE matter_id = %s AND kind = 'similar'", [m["id"]]):
        from Backend.casespace.research import discover

        found = discover.similar(matter_uid, question_uid=out["question"], extra=SIMILAR_DESCRIPTION, limit=5, who=p)
        if found.get("run_uid"):
            runs_made.append("similar")

    # (b) a run that keeps no judgments. This is a **raw insert**, against the
    #     rest of this file's rule, and the reason is the warning above: there
    #     is no writer for a run of this shape that does not also do something
    #     to the corpus or call a model. `position` is the honest kind to
    #     write, because the seed really does write a position for this
    #     question (`set_conclusion`, above) — the row records something that
    #     happened, rather than inventing a check that did not.
    if question_id and not fetch_one(
        "SELECT id FROM matter_research_runs WHERE matter_id = %s AND kind = 'position'", [m["id"]]
    ):
        execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, result_ids, result, status, created_by_user_id, finished_at) "
            "VALUES (%s, %s, %s, 'position', %s, %s, %s, %s, %s, %s, 'complete', %s, NOW()) RETURNING id",
            [m["id"] and int(m["organization_id"]), m["id"], question_id, QUESTION[:200],
             as_jsonb({"method": "seed"}), as_jsonb({}), as_jsonb({"searched": [], "not_searched": []}),
             as_jsonb([]), as_jsonb({"position": CONCLUSION, "adopted": False}), int(m["owner_user_id"])],
            returning=True,
        )
        runs_made.append("position")
    out["runs"] = runs_made

    # --- the provisions this matter is about --------------------------------
    #
    # Recorded because two screens need it and neither could be exercised
    # without it: a provision recorded here is the one way into the provision
    # page, and `provisions` is also the richest "Research this" source there
    # is — `from_object.suggest` generates two questions *per provision*
    # ("What are the ingredients of an offence under X?", "What considerations
    # govern bail in a case under X?") where every other field gives none.
    #
    # ⚠️ `provisions` is a `many` field, so `add_value` is the writer, not
    # `set_value`: the latter would mark the previous provision outdated and
    # leave the field holding one. A re-run is idempotent because the fact's
    # value is matched before it is added.
    recorded = [str(v.get("value")) for v in _field_values(matter_uid, "provisions", p)]
    added = []
    for name in PROVISIONS:
        if name not in recorded:
            facts.add_value(matter_uid, "provisions", name, source={"label": MARKER}, who=p)
            added.append(name)
    out["provisions"] = {"added": added, "already_there": [n for n in PROVISIONS if n in recorded]}

    # --- the matter's stage and the relief it asks for ----------------------
    #
    # Both are `many=False`, so `set_value` is the writer here where
    # `provisions` needed `add_value`. Recorded for the comparison screen: see
    # STAGE above for why a table with an unrecorded matter side demonstrates
    # nothing.
    stage_set = []
    for key, value in (("case_stage", STAGE), ("relief_sought", RELIEF)):
        held = _field_values(matter_uid, key, p)
        if not any(str(v.get("value")) == value for v in held):
            facts.set_value(matter_uid, key, value, source={"label": MARKER}, who=p)
            stage_set.append(key)
    out["frame"] = {"set": stage_set}

    # --- a deep-research run that was stopped part of the way through -------
    #
    # ⛔ **Not started, and it must never be.** `POST /research/deep` does real
    # work -- one call has produced a search, a contrary search, four treatment
    # reads and a position -- and treatment is corpus-wide and irreversible.
    # See the warning above `runs_made`.
    #
    # ⚠️ **So this row is a fixture, and unlike the `position` row above it
    # records something that did NOT happen: nothing was searched for it.** It
    # is here because the deep report is the one screen whose every state --
    # a finished step, a failed one, a part never reached, `can_resume`, and
    # `incomplete` -- is read out of `result` and `status`, and there is no way
    # to reach any of them without a run.
    #
    # What it does *not* fabricate: the judgments. `result.parts.authorities`
    # is filled from the judgments the seed really saved on this matter
    # (`matter_research_items`, real corpus rows), so every result card in the
    # report is a judgment that exists. Only the run around them is made up.
    #
    # `cancelled` is the status chosen on purpose: it is the one that makes the
    # backend answer `can_resume: true`, so the resume control -- the part of
    # this screen most easily got wrong -- can be exercised at all.
    if question_id and not fetch_one(
        "SELECT id FROM matter_research_runs WHERE matter_id = %s AND kind = 'deep'", [m["id"]]
    ):
        cards = [
            {"case_uid": r["case_uid"], "title": r["title"], "citation": r.get("citation"),
             "court": r.get("court"), "year": r.get("year")}
            for r in fetch_all(
                "SELECT case_uid::text AS case_uid, title, citation, court, decision_year AS year "
                "  FROM matter_research_items WHERE matter_id = %s AND %s = ANY(tags) LIMIT 5",
                [m["id"], MARKER],
            )
        ]
        now = "2026-12-18T00:00:00+00:00"
        steps = {
            "frame": {"status": "done", "at": now},
            "authorities": {"status": "done", "at": now, "found": len(cards)},
            # A failed part is recorded with its reason and the job goes on --
            # it is not a failed run, and the screen has to show the two apart.
            "similar": {"status": "failed", "at": now,
                        "reason": "The matter does not record the three key terms a similar-case search needs."},
            # `contrary` onwards are left absent, which is how a stopped run
            # looks: the report then says "Not reached: the research was
            # stopped before this part."
        }
        parts = {
            "frame": {"items": [{"key": "case_stage", "label": "Stage", "value": STAGE}],
                      "provisions": list(PROVISIONS), "unsettled": [], "unknown": []},
            "authorities": {"results": cards, "total": len(cards)},
            "plan": {"strategy": "Seeded fixture: the plan this run would have used.",
                     "assumptions": ["The question is about criminal procedure."]},
        }
        execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, result_ids, result, incomplete, status, created_by_user_id, finished_at) "
            "VALUES (%s, %s, %s, 'deep', %s, %s, %s, %s, %s, %s, %s, 'cancelled', %s, NOW()) RETURNING id",
            [int(m["organization_id"]), m["id"], question_id, QUESTION[:200],
             as_jsonb({"steps": ["frame", "authorities", "similar", "contrary", "treatment", "provisions",
                                 "position"]}),
             as_jsonb({"options": {"write_position": True}}),
             as_jsonb({"searched": [], "not_searched": []}), as_jsonb([]),
             as_jsonb({"steps": steps, "parts": parts}),
             as_jsonb([{"part": "similar", "label": "Looking for similar cases",
                        "reason": "The matter does not record the three key terms a similar-case search needs."}]),
             int(m["owner_user_id"])],
            returning=True,
        )
        out["runs"].append("deep")

    return out


def _field_values(matter_uid: str, key: str, p) -> list[dict]:
    """What a field already holds, so the seed can be run twice."""
    try:
        view = facts.field_view(matter_uid, key, who=p)
    except Exception:  # noqa: BLE001  -- nothing recorded yet is not an error here
        return []
    value = view.get("value")
    if isinstance(value, list):
        return [v for v in value if isinstance(v, dict)]
    return [value] if isinstance(value, dict) else []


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
    # ⚠️ **A run outlives its question, so it has to be deleted on purpose.**
    # `matter_research_runs.question_id` is ON DELETE **SET NULL** (checked),
    # which is deliberate on the backend's side — `casespace_research_check`
    # asserts that removing a question keeps its searches in the matter's
    # research. For a fixture it means the opposite of what is wanted: a suite
    # that searches, or asks for similar cases, leaves a run behind on every
    # run, and the next one starts against a matter the last one changed. Read
    # the ids while the question still owns them.
    run_ids = [
        r["id"]
        for r in fetch_all(
            "SELECT r.id FROM matter_research_runs r JOIN matter_research_questions q ON q.id = r.question_id "
            " WHERE r.matter_id = %s AND q.question = %s",
            [m["id"], QUESTION],
        )
    ]
    runs_gone = gone("DELETE FROM matter_research_runs WHERE id = ANY(%s) RETURNING id", [run_ids]) if run_ids else 0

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
    # Its items go with it: `matter_research_collection_items` is ON DELETE
    # CASCADE (checked, not assumed).
    coll_gone = gone(
        "DELETE FROM matter_research_collections WHERE matter_id = %s AND name = %s RETURNING id",
        [m["id"], COLLECTION_NAME],
    )
    # ⚠️ **The exports are drafts of the matter, and they carry no marker of
    # the seed's.** `export.memo` and `export.authority_list` call
    # `create_artifact(..., matter.uid, ...)`, so every run of a browser suite
    # that presses either button leaves a real draft behind — and the matter's
    # draft count and the nav badge grow on every run. The two `artifact_type`
    # values are written by nothing else in this repo, which is what makes this
    # precise enough to delete by.
    exports_gone = gone(
        "DELETE FROM workspace_artifacts WHERE matter_id = %s "
        "  AND artifact_type = ANY(%s) RETURNING id",
        [m["id"], ["research_memo", "authority_list"]],
    )
    # ⚠️ **A question taken up from a suggestion is not `QUESTION`.** Its text
    # comes from `from_object`'s own templates, so the delete above misses it
    # entirely — what identifies it is `origin = 'suggested'`, which only
    # `transfer.question_from_suggestion` writes. Its runs are already gone
    # with it only because it has none; anything that searched one would need
    # the same read-ids-first treatment as above.
    suggested_gone = gone(
        "DELETE FROM matter_research_questions WHERE matter_id = %s AND origin = 'suggested' RETURNING id",
        [m["id"]],
    )
    # The provisions recorded for the provision page and the field suggestions.
    # Matched on the seed's own source label, so a provision a lawyer recorded
    # themselves is left alone.
    provisions_gone = gone(
        "DELETE FROM matter_facts WHERE matter_id = %s AND field_key = 'provisions' "
        "  AND source_label = %s RETURNING id",
        [m["id"], MARKER],
    )
    # The stage and the relief, recorded for the comparison screen.
    #
    # ⚠️ **These leaked until 18 Dec 2026.** The block above deletes
    # `field_key = 'provisions'` only, so the two facts added for the
    # comparison survived every purge: `status` `user_confirmed`, the seed's
    # own source label, and nothing to remove them. A fixture that outlives its
    # purge is the one thing this file exists to prevent, because the next
    # suite then starts against a matter the last one changed. Matched on the
    # seed's own label, so a stage a lawyer recorded themselves is left alone.
    frame_gone = gone(
        "DELETE FROM matter_facts WHERE matter_id = %s AND field_key = ANY(%s) "
        "  AND source_label = %s RETURNING id",
        [m["id"], ["case_stage", "relief_sought"], MARKER],
    )
    return {"matter": m["uid"], "saved_items": items_gone, "questions": qs_gone,
            "questions_taken_up": suggested_gone, "argument_records": recs_gone,
            "records_the_exits_made": derived_gone, "collections": coll_gone,
            "exported_drafts": exports_gone, "runs": runs_gone, "provisions": provisions_gone,
            "frame": frame_gone}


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
