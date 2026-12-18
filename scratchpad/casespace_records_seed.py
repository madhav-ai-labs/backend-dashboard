"""Seed a matter so a record can be *opened* — history, links and deleting.

`casespace-record-detail-check.mjs` drives the record detail screen, and three
of its assertions need state that no matter has by default:

* **a record with more than one version**, so "what it said before" is not a
  single row and "put this back" has somewhere to go;
* **a link between two records**, so the links panel has a row to remove and a
  duplicate to refuse;
* **a record whose dependents make deleting interesting** — the one carrying the
  link, so `getRecordDependents` reports a link that would go with it.

Phase 6 added what the hearing, the case map and the person screens need:

* **two hearings with dates**, the earlier one *held* with its outcome, so
  `prepare`'s `previous` is a real hearing and not `None`. ⚠️ `previous` is
  chosen by `occurred_on <`, so both dates must be set and the earlier one must
  genuinely be earlier — a hearing with no date is never anybody's previous.
* **links from the later hearing** to an issue, an authority and a person, so
  `prepare` has something in more than one of its groups and the case map has
  a second depth to draw.
* **two people**, because this matter has none at all: `matter_entities` is
  empty here, and a person screen with nothing to open asserts nothing.

⚠️ **`matter_entities` has no `source_label`** — `entities.create` hardcodes
`origin='user_provided'`. The marker goes in `notes` instead, and `purge`
matches on it there. Do not reach for a column that is not in the table.

It is a sibling of `casespace_research_seed.py` rather than part of it: that one
is about research reaching the matter, this one is about the record layer, and a
suite should be able to seed one without the other.

Run it from the workspace root (the app imports as `Backend.main:app`):

    Backend/.venv/Scripts/python.exe Backend/scratchpad/casespace_records_seed.py
    Backend/.venv/Scripts/python.exe Backend/scratchpad/casespace_records_seed.py purge

`--matter <uid>` targets another matter. Both actions print JSON and are
idempotent: seeding twice reports what was already there instead of writing a
second copy.

⚠️ **Purge before running the backend suites.** Measured 15 Dec 2026 for the
research seed: rows it left behind made `casespace_research_check` report 2
failures of 104 against correct code, because the assertions that count a
matter's research are not all scoped to their own fixture. `casespace_records_check`
builds its own matter and is better insulated, but the house rule is the house
rule (`../CLAUDE.md`: "Backend suites run one at a time, with nothing else
touching the DB"). Purge, run the suite, re-seed.

⚠️ **The browser suite writes, and `purge` is how you get back.** Driving the
screen restores a version (which adds another) and may remove the link. Purge
and re-seed between runs rather than wondering why a count is off.
"""

from __future__ import annotations

import argparse
import json
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parents[2]))

from Backend.authz.principal import acting_as, user_principal  # noqa: E402
from Backend.casespace import entities, hearings, links, records  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one  # noqa: E402

#: Stamped on every record this script writes, as its `source_label`, and the
#: only thing `purge` matches on.
#:
#: ⚠️ **It goes through `source={"label": …}`, which is the only way in.**
#: `records._source_args` accepts `document_uid` or `label` and **silently drops
#: anything else**, so passing `origin` writes nothing and `purge` would then
#: match no rows at all. `label` sets `origin='note'` and `source_label` to this.
#:
#: ⚠️ **Never `method`.** `matter_records.method` is a CLOSED vocabulary —
#: `CHECK (method IN ('user','rule','model'))` — and it says *how the value was
#: arrived at*, not which code wrote the row. Putting a script's name there is
#: what made `casespace_records_backfill.py --apply` die with a `CheckViolation`
#: in front of the user on 15 Dec 2026.
MARKER = "casespace-records-seed"

#: The two Review rows. Titles are how the seed finds its own again.
CONTRADICTION_TITLE = "The time of the arrest differs between two accounts"
GAP_TITLE = "The seizure memo is not in the papers"
ORDER_TITLE = "Interim protection granted, notice issued"

#: The dev org's own matter ("Gurbaksh Singh Sibbia v. State of Punjab"), which
#: the browser suite can reach with `AUTH_DISABLED=true` and no password.
#: ⚠️ `test@madhav.example` has 2FA enrolled, so `check-auth.mjs` refuses to
#: sign in as it — a suite wanting that account's matter cannot run at all.
DEFAULT_MATTER = "3c4ea32b-ccb2-4b61-9d2e-38a77556734e"

#: `(title, body, data)` for the two issues the suite works with. The first is
#: the one that gets a history and the link; the second is what it links to.
ISSUES: tuple[tuple[str, str, dict], ...] = (
    (
        "Whether the arrest was made without recording the grounds in writing",
        "The grounds of arrest are said to have been read out but not recorded. "
        "This goes to the legality of the arrest itself, not merely to bail.",
        {"issue_type": "legal"},
    ),
    (
        "Whether the seizure memo was signed by an independent witness",
        "Both attesting witnesses are police officers of the same station.",
        {"issue_type": "factual"},
    ),
)

#: The two edits that give the first issue its history. Each is a real change a
#: lawyer would make, with the note they would leave.
EDITS: tuple[tuple[dict, str], ...] = (
    (
        {"body": "The grounds of arrest are said to have been read out but not recorded in writing. "
                 "This goes to the legality of the arrest itself, not merely to bail."},
        "Said 'in writing' plainly — the point is the record, not the reading out.",
    ),
    (
        {"state": "open",
         "body": "The grounds of arrest were read out but not recorded in writing. The arrest memo "
                 "is silent on them. This goes to the legality of the arrest itself, not merely to bail."},
        "Added what the arrest memo shows.",
    ),
)

LINK_RELATION = "related"
LINK_NOTE = "Both go to how the arrest and seizure were carried out."

#: `(title, date, court, purpose)` for the two hearings. The first is the one
#: that has already happened; the second is what the lawyer is preparing for.
#: ⚠️ Dates are fixed, not relative to today — a seed whose fixture drifts with
#: the clock makes a suite that passes in December and fails in January.
HEARINGS: tuple[tuple[str, str, str, str], ...] = (
    ("Bail application moved", "2026-11-18", "Sessions Court, Patiala",
     "Application under section 438 moved and taken on board."),
    ("Bail application heard", "2026-12-22", "Sessions Court, Patiala",
     "Arguments on the anticipatory bail application."),
)

#: What came of the first hearing, in the shape `record_outcome` takes.
OUTCOME = {
    "outcome": "Adjourned at the request of the State to file a reply.",
    "state": "adjourned",
    "adjournment_reason": "The State sought time to file its reply.",
    "directions": ["Reply to be filed within two weeks.",
                   "Rejoinder, if any, before the next date."],
    "observations": "The court observed that the grounds of arrest were not on the record before it.",
}

#: `(name, kind, roles, note)` for the people. This matter records none at all.
PEOPLE: tuple[tuple[str, str, list[str], str], ...] = (
    ("Gurbaksh Singh Sibbia", "person", ["petitioner", "client"],
     "The appellant, who moved the application."),
    ("Inspector R. S. Dhillon", "person", ["investigating_officer"],
     "Investigating officer named in the arrest memo."),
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


def _seeded(matter_id: int) -> list[dict]:
    """The records this script has already written, oldest first."""
    return fetch_all(
        """
        SELECT record_uid::text AS uid, title, version
          FROM matter_records
         WHERE matter_id = %s AND source_label = %s
         ORDER BY id
        """,
        [matter_id, MARKER],
    )


def _seeded_people(matter_id: int) -> list[dict]:
    """The people this script has written. The marker lives in `notes`, because
    `matter_entities` has no `source_label` column to put it in."""
    return fetch_all(
        """
        SELECT entity_uid::text AS uid, name
          FROM matter_entities
         WHERE matter_id = %s AND notes LIKE %s AND merged_into_id IS NULL
         ORDER BY id
        """,
        [matter_id, f"%[{MARKER}]%"],
    )


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

def seed(matter_uid: str) -> dict:
    matter = _matter(matter_uid)
    principal = user_principal(matter["owner_user_id"], matter["organization_id"])

    out: dict = {
        "matter": matter["uid"],
        "matter_title": matter["title"],
        "acting_as": matter["email"],
        "records": [],
        "link": None,
        "already_there": 0,
    }

    with acting_as(principal):
        existing = {r["title"]: r for r in _seeded(matter["id"])}

        made: list[dict] = []
        for title, body, data in ISSUES:
            if title in existing:
                out["already_there"] += 1
                made.append(existing[title])
                continue
            row = records.create(
                matter_uid,
                "issue",
                title,
                body=body,
                data=data,
                # `label` is the only key that reaches `source_label`; `method`
                # is the closed `user|rule|model` vocabulary and `create` sets it.
                source={"label": MARKER},
                who=principal,
            )
            made.append({"uid": row["record_uid"], "title": title, "version": row.get("version", 1)})

        first = made[0]

        # A history, so "what it said before" has something in it. Each edit is
        # one version; `base_version` is sent so a stale write would be refused
        # rather than taken, exactly as the screen does it.
        current = records.get(matter_uid, first["uid"], who=principal)
        for patch, note in EDITS:
            if current["version"] > len(EDITS):
                break  # already edited on an earlier run
            current = records.update(
                matter_uid,
                first["uid"],
                dict(patch),
                base_version=current["version"],
                note=note,
                who=principal,
            )
        first["version"] = current["version"]

        for r in made:
            out["records"].append({"uid": r["uid"], "title": r["title"], "version": r.get("version")})

        # One link, both ends in this matter. `create` answers 409 `duplicate`
        # for a link that is already there, which is what makes this idempotent.
        try:
            link = links.create(
                matter_uid,
                "record", made[0]["uid"],
                "record", made[1]["uid"],
                LINK_RELATION,
                note=LINK_NOTE,
                who=principal,
            )
            out["link"] = link.get("link_uid")
        except Exception as exc:  # noqa: BLE001 - reported, not swallowed
            # Says which it was rather than assuming a duplicate.
            out["link"] = f"not made — {type(exc).__name__}: {exc}"

        # ---- hearings ---------------------------------------------------
        # Two, so `prepare` has a `previous`. The earlier one is given its
        # outcome, because "what came of the last one" is the panel that most
        # needs something real behind it.
        out["hearings"] = []
        hearing_uids: list[str] = []
        for title, date, court, purpose in HEARINGS:
            if title in existing:
                out["already_there"] += 1
                hearing_uids.append(existing[title]["uid"])
                out["hearings"].append({"uid": existing[title]["uid"], "title": title, "date": date})
                continue
            row = records.create(
                matter_uid, "hearing", title,
                state="scheduled", date=date,
                data={"court": court, "purpose": purpose},
                source={"label": MARKER}, who=principal,
            )
            hearing_uids.append(row["record_uid"])
            out["hearings"].append({"uid": row["record_uid"], "title": title, "date": date})

        earlier, later = hearing_uids[0], hearing_uids[1]
        got = records.get(matter_uid, earlier, who=principal)
        if got.get("state") == "scheduled":
            hearings.record_outcome(matter_uid, earlier, base_version=got["version"],
                                    who=principal, **OUTCOME)
            out["outcome_recorded"] = True
        else:
            out["outcome_recorded"] = "already there"

        # ---- a contradiction and a gap -----------------------------------
        #
        # The Review screen reads `matter_records` of kinds `contradiction` and
        # `gap`, and **this database held none of either**, so that whole screen
        # rendered its empty state and nothing on it could be driven. They are
        # created here rather than by `detect`, which reads the matter's
        # documents with rules and a model and would give a different fixture
        # each run.
        #
        # ⚠️ `dimension` is not decoration: `from_object._DIMENSION_WORDS` maps
        # it to the words a suggested question is written with, so `time`
        # produces "a discrepancy in **the time** of an event between two
        # accounts". A dimension this map does not hold falls back to "the
        # facts" and the question stops being about anything in particular.
        out["review"] = {}
        for kind, title, data in (
            (
                "contradiction",
                CONTRADICTION_TITLE,
                {
                    "dimension": "time",
                    "a": {"value": "11:30 pm", "quote": "The accused was apprehended at about 11:30 pm on the night "
                                                        "in question.", "source_label": MARKER},
                    "b": {"value": "2:15 am", "quote": "He was taken into custody at 2:15 am, after the raid had "
                                                       "concluded.", "source_label": MARKER},
                    "why_same": "both describe the moment of apprehension on the same night",
                    "possible_explanation": "one records the time of the raid and the other the time of arrest",
                },
            ),
            ("gap", GAP_TITLE, {"gap_type": "evidence", "basis": "The seizure memo is referred to in the case diary "
                                                                 "but is not among the papers in this matter."}),
            # ⚠️ **This one exists to have NOTHING suggested about it**, and it
            # is the only kind on this matter that can. `from_object` has
            # templates for seven of the nine record kinds and none for `order`,
            # so "Research this" on it answers `none_found` — the state a
            # screen must handle and the hardest one to reach, because the two
            # kinds that reach it are `order` (which this matter held none of)
            # and `timeline_event` (whose section has no detail route at all).
            # A `hearing` with no question in its note answers the same way,
            # but hearings open in `HearingPrepare`, not `RecordDetail`.
            (
                "order",
                ORDER_TITLE,
                {
                    "court": "High Court of Punjab & Haryana",
                    "order_type": "interim",
                    "directions": ["Notice to issue.", "Interim protection from arrest until the next date."],
                },
            ),
        ):
            found = fetch_one(
                "SELECT record_uid::text AS uid FROM matter_records "
                " WHERE matter_id = %s AND kind = %s AND title = %s",
                [matter["id"], kind, title],
            )
            if found:
                out["already_there"] += 1
                out["review"][kind] = found["uid"]
                continue
            row = records.create(matter_uid, kind, title, data=data, source={"label": MARKER}, who=principal)
            out["review"][kind] = row["record_uid"]

        # ---- people -----------------------------------------------------
        out["people"] = []
        person_uids: list[str] = []
        seeded_people = {p["name"]: p for p in _seeded_people(matter["id"])}
        for name, kind, roles, note in PEOPLE:
            if name in seeded_people:
                out["already_there"] += 1
                person_uids.append(seeded_people[name]["uid"])
                out["people"].append({"uid": seeded_people[name]["uid"], "name": name})
                continue
            row = entities.create(matter_uid, name, kind=kind, roles=list(roles),
                                  notes=f"{note} [{MARKER}]", who=principal)
            person_uids.append(row["entity_uid"])
            out["people"].append({"uid": row["entity_uid"], "name": name})

        # ---- what the coming hearing reaches ------------------------------
        # One link per group `prepare` reports, so an empty group on the screen
        # means an empty group in the data and not an unseeded fixture.
        out["hearing_links"] = []
        authority = fetch_one(
            # ⚠️  has no ; a withdrawn record carries
            # / instead. Only the kind and the matter are needed here.
            "SELECT record_uid::text AS uid FROM matter_records WHERE matter_id = %s AND kind = 'authority' "
            "ORDER BY id LIMIT 1", [matter["id"]])
        # ⚠️ `links.RELATIONS` is a CLOSED vocabulary of fifteen. `about`,
        # `involves` and `relies_on` read naturally and are not in it, so they
        # raise FieldError and no link is made. Check the list before inventing
        # a word that sounds right.
        wanted: list[tuple[str, str, str, str]] = [
            ("record", made[0]["uid"], "concerns", "The hearing is listed on this issue."),
            ("entity", person_uids[0], "mentions", "Appears in person."),
        ]
        if authority:
            wanted.append(("record", authority["uid"], "cites",
                           "To be cited on the question of grounds of arrest."))
        for to_type, to_uid, relation, note in wanted:
            try:
                link = links.create(matter_uid, "record", later, to_type, to_uid,
                                    relation, note=note, who=principal)
                out["hearing_links"].append({"to": to_uid, "relation": relation,
                                             "link_uid": link.get("link_uid")})
            except Exception as exc:  # noqa: BLE001 - reported, not swallowed
                # ⚠️ Only a duplicate is "already there". Reporting every failure
                # that way once hid three links that were never made, because
                # the relation words were not in the vocabulary.
                out["hearing_links"].append({
                    "to": to_uid, "relation": relation,
                    "link_uid": None,
                    "refused": f"{type(exc).__name__}: {exc}",
                })

        dependents = records.dependents(matter_uid, first["uid"], who=principal)
        out["dependents"] = {
            "may_delete": dependents.get("may_delete"),
            "links": dependents.get("links"),
            "message": dependents.get("message"),
        }

    out["note"] = (
        "The first record now has a history and a link. Deleting it reports the link that "
        "would go with it, which is what the delete assertion reads."
    )
    return out


# ---------------------------------------------------------------------------
# Purge
# ---------------------------------------------------------------------------

def purge(matter_uid: str) -> dict:
    matter = _matter(matter_uid)
    principal = user_principal(matter["owner_user_id"], matter["organization_id"])
    counts = {"links": 0, "versions": 0, "records": 0, "people": 0}

    with acting_as(principal):
        seeded = _seeded(matter["id"])
        uids = [r["uid"] for r in seeded]
        if uids:
            # Links first: a link outlives neither end, and deleting the record
            # through the module would take them anyway — doing it here makes
            # the count honest rather than implicit.
            gone = execute(
                """
                DELETE FROM matter_links
                 WHERE matter_id = %s
                   AND ((from_type = 'record' AND from_uid = ANY(%s))
                     OR (to_type = 'record' AND to_uid = ANY(%s)))
                RETURNING id
                """,
                [matter["id"], uids, uids],
            )
            counts["links"] = len(gone or [])

            gone = execute(
                "DELETE FROM matter_record_versions WHERE record_id IN "
                "(SELECT id FROM matter_records WHERE matter_id = %s AND source_label = %s) RETURNING id",
                [matter["id"], MARKER],
            )
            counts["versions"] = len(gone or [])

            gone = execute(
                "DELETE FROM matter_records WHERE matter_id = %s AND source_label = %s RETURNING id",
                [matter["id"], MARKER],
            )
            counts["records"] = len(gone or [])

        # People, and any link holding one. Separate from the block above
        # because the records may be gone while the people are still here —
        # `uids` is empty on a re-purge and the whole block above is skipped.
        people = [p["uid"] for p in _seeded_people(matter["id"])]
        if people:
            gone = execute(
                """
                DELETE FROM matter_links
                 WHERE matter_id = %s
                   AND ((from_type = 'entity' AND from_uid = ANY(%s))
                     OR (to_type = 'entity' AND to_uid = ANY(%s)))
                RETURNING id
                """,
                [matter["id"], people, people],
            )
            counts["links"] += len(gone or [])
            gone = execute(
                "DELETE FROM matter_entities WHERE matter_id = %s AND notes LIKE %s RETURNING id",
                [matter["id"], f"%[{MARKER}]%"],
            )
            counts["people"] = len(gone or [])

    return {"matter": matter["uid"], **counts}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("action", nargs="?", default="seed", choices=["seed", "purge"])
    ap.add_argument("--matter", default=DEFAULT_MATTER)
    args = ap.parse_args()

    result = purge(args.matter) if args.action == "purge" else seed(args.matter)
    print(json.dumps(result, indent=2, default=str))
    # ⚠️ Flush before any hard exit: `run_battery.py` captures stdout as a pipe,
    # which Python block-buffers, and the tail would be discarded.
    sys.stdout.flush()


if __name__ == "__main__":
    main()
