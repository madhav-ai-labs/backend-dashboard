"""Convert a matter's legacy metadata arrays into CaseSpace records. Dry run unless --apply.

    python Backend/scripts/casespace_records_backfill.py                  # report only
    python Backend/scripts/casespace_records_backfill.py --apply          # write the records
    python Backend/scripts/casespace_records_backfill.py --matter <uid>   # one matter

Before CaseSpace, a matter's chronology, issues, evidence and saved authorities
were untyped arrays in `workspace_matters.metadata`. They are rows now
(`matter_records`), and the matter's screens read the rows. A matter that
predates the change would therefore show nothing where it used to show
something, which is what this script exists to prevent.

**It reads `workspace_matters` and writes only `matter_records`.** The corpus
schema is not ours to migrate; the records store is. The legacy arrays are
**left exactly as they are** — nothing reads them once the screens move over, so
removing them would buy nothing and give up the ability to run this again.

Four things worth knowing before reading the table below:

1. **Every record is written `user_provided`, never `extracted`.** A lawyer
   typed these into the old screens. `extracted` would claim Madhav read them
   out of a document, and nothing here has a document, a page or a passage.
   `origin` and `method` name this script, and the audit event's actor is
   `system`, because no person performed the migration.
2. **It is idempotent**, on `matter_records`'s own
   `(matter_id, kind, dedupe_key)` unique index, so `insert` returns None for
   something already recorded. Running it twice writes nothing the second time,
   and a run interrupted halfway can simply be run again.
3. **`citations` and `saved_cases` are the same judgments twice.** Measured on
   this database: five of each, and all five `case_uid`s overlap exactly. They
   are deduplicated here on `case_uid`, keeping the `citations` row because it
   carries the lawyer's note. Without this the backfill would record ten
   authorities for five judgments.
4. **The legacy `hearings` array is skipped, and that is a decision.** Its items
   carry a court, a room, a time and a case name — and **no date**. A hearing
   record is mirrored onto the calendar (`casespace/hearings.py::sync_calendar`)
   and appears in the composed timeline, so an undated one would put an entry
   on the calendar on no day and a hearing in the chronology with nothing to
   order it by. Reported as skipped with the reason rather than guessed at.

| array | becomes | title | body |
|---|---|---|---|
| `timeline` | `timeline_event` | first sentence of `text` | `text`, and `date` kept verbatim |
| `issues` | `issue` (`open`) | first sentence of `text` | `text` |
| `evidence_map` | `evidence` | `title` | `text` |
| `citations` | `authority` (`to_review`) | `case_name` | `quote` |
| `saved_cases` | `authority` (`to_review`) | `case_name` | — |
| `hearings` | — | — | skipped: no date |

A date is kept as the lawyer wrote it (`date_text`) and parsed to `occurred_on`
only when it is unambiguous: `fields.parse_date` reads "03 Nov 1977" and
declines "Nov 1977", which is the behaviour this wants and the reason nothing
here does its own date arithmetic.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.authz import resources as res  # noqa: E402
from Backend.casespace import records  # noqa: E402
from Backend.db import db_cursor, fetch_all  # noqa: E402

#: What this script writes as the record's provenance. `origin` is read by the
#: screens; `method` is what a later reader greps for to find these rows.
#: Where the row came from. Free text (no CHECK), and the only place this
#: script's own name belongs. Not used to render the source here, because
#: `source_type="note"` takes precedence in `records._view`.
ORIGIN = "backfill"
# A lawyer typed these into the old matter, so they are `user_provided`. Never
# `extracted`, which claims Madhav read them off a document and would put a
# source on the record that nothing stands behind.
STATUS = "user_provided"
# ⚠️ `method` is a CLOSED vocabulary — `schema/casespace.sql` constrains it to
# `user`, `rule` or `model`, and it says *how the value was arrived at*, not
# which code wrote the row. A lawyer typed these, so it is `user`. The name of
# this script belongs in `origin`, which has no such constraint. Writing a
# script name here raises `matter_records_method_check` on the first insert,
# which only `--apply` reaches.
METHOD = "user"

#: Legacy array -> the kind it becomes. `hearings` is deliberately absent; see
#: the module docstring. `tags` and `notes` are not records of any kind.
ARRAYS: tuple[str, ...] = ("timeline", "issues", "evidence_map", "citations", "saved_cases")

#: Arrays present on a matter that this script knowingly does not convert, and
#: why — printed, so a skip is never silent.
SKIPPED: dict[str, str] = {
    "hearings": "no date on the legacy item; an undated hearing would reach the calendar",
    "tasks": "tasks have their own storage and are not records",
    "notes": "notes have their own storage and are not records",
    "tags": "not a record of any kind",
}


def _one_line(text: Any) -> str:
    return " ".join(str(text or "").split())


def _title_from(text: Any, limit: int = 120) -> str:
    """A title for a legacy item that has only prose. The first sentence, or the
    first `limit` characters at a word boundary — never a word cut in half."""
    line = _one_line(text)
    if not line:
        return ""
    for stop in (". ", "? ", "! "):
        head = line.split(stop)[0]
        if head != line and len(head) <= limit:
            return head + stop.strip()
    if len(line) <= limit:
        return line
    cut = line[:limit].rsplit(" ", 1)[0]
    # "..." and not an ellipsis character, for the same cp1252 reason as the
    # skip notes: a truncated title is printed in this script's own table.
    return (cut or line[:limit]).rstrip(",;:") + "..."


def _planned(kind: str, dedupe: str, title: str, *, body: str | None = None, date: str | None = None,
             data: dict[str, Any] | None = None, source_label: str | None = None) -> dict[str, Any]:
    return {"kind": kind, "dedupe_key": f"{ORIGIN}:{dedupe}", "title": title, "body": body or None,
            "date": date or None, "data": data or {}, "source_label": source_label}


def plan_for(metadata: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    """What this matter's arrays would become. Pure: reads nothing, writes nothing."""
    planned: list[dict[str, Any]] = []
    notes: list[str] = []

    def items(key: str) -> list[dict[str, Any]]:
        value = metadata.get(key)
        return [i for i in value if isinstance(i, dict)] if isinstance(value, list) else []

    for item in items("timeline"):
        title = _title_from(item.get("text"))
        if not title:
            continue
        planned.append(_planned("timeline_event", f"timeline:{item.get('id')}", title,
                                body=_one_line(item.get("text")), date=_one_line(item.get("date")),
                                source_label="Recorded before CaseSpace"))

    for item in items("issues"):
        title = _title_from(item.get("text"))
        if not title:
            continue
        planned.append(_planned("issue", f"issues:{item.get('id')}", title,
                                body=_one_line(item.get("text")),
                                source_label="Recorded before CaseSpace"))

    for item in items("evidence_map"):
        title = _title_from(item.get("title") or item.get("text"))
        if not title:
            continue
        planned.append(_planned("evidence", f"evidence_map:{item.get('id')}", title,
                                body=_one_line(item.get("text")),
                                source_label="Recorded before CaseSpace"))

    # Authorities come from two arrays holding the same judgments. The key is the
    # judgment, not the array, so the second sighting of one is dropped here and
    # would be refused by the unique index even if it were not.
    seen_cases: set[str] = set()
    for key in ("citations", "saved_cases"):
        for item in items(key):
            case_uid = _one_line(item.get("case_uid")) or None
            title = _one_line(item.get("case_name")) or _title_from(item.get("quote"))
            if not title:
                continue
            if case_uid and case_uid in seen_cases:
                continue
            if case_uid:
                seen_cases.add(case_uid)
            # The legacy `quote` is a lawyer's note about the judgment as often
            # as it is the court's words, and `AuthorityData.passage` means the
            # court said it. Kept as the record's own body, which claims
            # neither.
            planned.append(_planned(
                "authority", f"authority:{case_uid or f'{key}:' + str(item.get('id'))}", title,
                body=_one_line(item.get("quote")) or None,
                data={"case_uid": case_uid} if case_uid else {},
                source_label="Saved before CaseSpace"))

    for key, why in SKIPPED.items():
        found = metadata.get(key)
        if isinstance(found, list) and found:
            # ASCII only. This line is captured and re-printed by
            # `run_battery.py`, which decodes a suite's output as UTF-8 with
            # `errors="replace"`; anything this script wrote in the console's
            # own codepage comes back as U+FFFD, and re-printing that to a
            # redirected stdout then raises. Cheap to avoid, so avoided.
            notes.append(f"{key} ({len(found)}): skipped - {why}")
    return planned, notes


def matters(matter_uid: str | None) -> list[dict[str, Any]]:
    where, params = "", []
    if matter_uid:
        where, params = "WHERE m.matter_uid::text = %s", [matter_uid]
    return fetch_all(
        f"""SELECT m.id, m.matter_uid::text AS matter_uid, m.title, COALESCE(m.metadata, '{{}}'::jsonb) AS metadata
            FROM workspace_matters m {where} ORDER BY m.id""", params)


def report(matter_uid: str | None) -> list[dict[str, Any]]:
    """Every matter with something to convert, and what it would become."""
    out: list[dict[str, Any]] = []
    for row in matters(matter_uid):
        planned, notes = plan_for(row["metadata"] or {})
        if not planned and not notes:
            continue
        out.append({"id": row["id"], "matter_uid": row["matter_uid"],
                    "title": _one_line(row["title"]) or "(untitled)", "planned": planned, "notes": notes})
    return out


def write(entry: dict[str, Any]) -> tuple[int, int]:
    """Write one matter's planned records. Returns (written, already there)."""
    matter = res.matter(entry["matter_uid"])
    if matter is None:
        print(f"  ! matter {entry['matter_uid']} could not be read - nothing written")
        return 0, 0
    written = already = 0
    # One transaction per matter: a matter is either converted or it is not.
    with db_cursor(commit=True) as cur:
        for item in entry["planned"]:
            row = records.insert(
                cur, matter, item["kind"], item["title"], body=item["body"], date=item["date"],
                data=item["data"], status=STATUS, origin=ORIGIN, method=METHOD,
                source_type="note" if item["source_label"] else None, source_label=item["source_label"],
                dedupe_key=item["dedupe_key"], actor=None,
            )
            if row is None:
                already += 1
            else:
                written += 1
    return written, already


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the records (default: report only)")
    parser.add_argument("--matter", help="one matter's uid (default: every matter)")
    args = parser.parse_args()

    entries = report(args.matter)
    if not entries:
        print("Nothing to convert: no matter carries a legacy array this script reads.")
        sys.stdout.flush()
        return 0

    total: dict[str, int] = {}
    for entry in entries:
        print(f"\nmatter {entry['id']}  {entry['title']}")
        print(f"  {entry['matter_uid']}")
        by_kind: dict[str, int] = {}
        for item in entry["planned"]:
            by_kind[item["kind"]] = by_kind.get(item["kind"], 0) + 1
            total[item["kind"]] = total.get(item["kind"], 0) + 1
        for kind, n in sorted(by_kind.items()):
            print(f"    {kind:16} {n}")
        for note in entry["notes"]:
            print(f"    {note}")

    print("\n" + "-" * 58)
    for kind, n in sorted(total.items()):
        print(f"  {kind:16} {n}")
    print(f"  {'TOTAL':16} {sum(total.values())}  across {len(entries)} matter(s)")

    if not args.apply:
        print("\nDry run. Re-run with --apply to write these records.")
        sys.stdout.flush()
        return 0

    print()
    written = already = 0
    for entry in entries:
        w, a = write(entry)
        written += w
        already += a
        print(f"  matter {entry['id']}: {w} written, {a} already recorded")
    print(f"\n{written} written, {already} already recorded.")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
