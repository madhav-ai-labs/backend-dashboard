"""Seed a matter so a record can be *opened* — history, links and deleting.

`casespace-record-detail-check.mjs` drives the record detail screen, and three
of its assertions need state that no matter has by default:

* **a record with more than one version**, so "what it said before" is not a
  single row and "put this back" has somewhere to go;
* **a link between two records**, so the links panel has a row to remove and a
  duplicate to refuse;
* **a record whose dependents make deleting interesting** — the one carrying the
  link, so `getRecordDependents` reports a link that would go with it.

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
from Backend.casespace import links, records  # noqa: E402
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
            out["link"] = f"already there ({type(exc).__name__})"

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
    counts = {"links": 0, "versions": 0, "records": 0}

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
