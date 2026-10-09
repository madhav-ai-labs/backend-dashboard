"""History entries: recorded once, counted, removable — and gone when their owner is.

Sessions used to be rare: a handful of seeded rows. The app now records one for
every piece of work — each search that found judgments, each judgment opened,
each draft generated — so the table grows with real use and holds what people
searched for. That changes what has to be true of it:

* **recording is idempotent.** `POST /sessions/record` identifies an entry by
  its kind and its subject; the second record of the same work updates the
  first instead of adding a row, under concurrency too, so a client never has
  to read before it writes;
* **a list says how much there is.** `GET /sessions` carries `total` and
  `has_more` beside its rows;
* **an entry can be removed**, through the same deletion walk as everything
  else: hidden at once, purged later, refused under a legal hold — and a purged
  entry keeps nothing of what it recorded, its query included;
* **`session_type` is a vocabulary**, not free text;
* **a deleted draft is not linked to**;
* **a person's history goes with their account**, wherever they recorded it —
  including the private history they kept while working inside a firm.

Needs the database; self-cleaning (fixture identities and everything they made).

    python Backend/scratchpad/sessions_check.py
"""
from __future__ import annotations

import threading
import time
import typing

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import PASSWORD, Fixture, Suite
from authz_http import Api, body

from Backend.account import deletion as account_deletion
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.retention import deletion, holds
from Backend.sessions import router as sessions_router, service as sessions

s = Suite("sessions")
fx = Fixture()
api = Api()
MARK = f"zzqx-sessions-{fx.run}"


def record(client, title: str, kind: str, **metadata):
    return client.post("/sessions/record", json={"title": title, "session_type": kind, "metadata": metadata})


def rows_of(user_id: int, *, org: int | None = None) -> list[dict]:
    return fetch_all("SELECT id, session_uid::text AS uid, organization_id, matter_id, title, session_type, metadata, "
                     "retention_state, updated_at FROM workspace_sessions WHERE user_id = %s "
                     + ("AND organization_id = %s " if org is not None else "") + "ORDER BY id",
                     [user_id, *([org] if org is not None else [])])


def purge_now(session_uid: str) -> dict:
    """Let a scheduled session's grace period end, and run its removal."""
    req = fetch_one("SELECT id FROM deletion_requests WHERE resource_type = 'session' AND resource_uid = %s "
                    "ORDER BY id DESC LIMIT 1", [session_uid])
    return deletion.execute(int(req["id"]), reason="suite", force_after=True)


try:
    alice, bob, boss = fx.user("Alice"), fx.user("Bob"), fx.user("Boss")
    firm = fx.firm("Chambers", owner=boss)
    fx.member(firm, alice, "junior_lawyer")
    A, B, AF = api.as_user(alice), api.as_user(bob), api.as_user(alice, firm)

    # ------------------------------------------------------------------ record
    s.section("recording a piece of work is idempotent")
    query = f"anticipatory bail {MARK}"
    first = record(A, query, "research", query=query)
    one = body(first)
    s.check("the first record makes the entry", first.status_code == 200 and one.get("recorded") == "created"
            and one.get("session_type") == "research" and one.get("title") == query, first.text[:160])
    s.check("in the caller's own context, outside any matter",
            one.get("organization_id") == alice.personal_id and one.get("matter_id") is None
            and one.get("user_id") == alice.id)
    time.sleep(0.05)
    again = body(record(A, f"  Anticipatory   BAIL {MARK} ", "research", query=f"ANTICIPATORY bail  {MARK}"))
    s.check("the same work again is the same entry, however it was spaced or cased",
            again.get("recorded") == "updated" and again.get("session_uid") == one.get("session_uid"), again)
    s.check("…brought back to the top, with its latest title",
            again.get("updated_at") > one.get("updated_at") and again.get("title") == f"Anticipatory BAIL {MARK}"
            and again.get("created_at") == one.get("created_at"), (one.get("updated_at"), again.get("updated_at")))
    s.check("there is still one row for it", len(rows_of(alice.id, org=alice.personal_id)) == 1)
    other_kind = body(record(A, query, "database", query=query))
    s.check("the same words in another mode are another entry",
            other_kind.get("recorded") == "created" and other_kind.get("session_uid") != one.get("session_uid"))
    case_uid = fetch_one("SELECT case_uid::text AS u FROM legal_cases ORDER BY id LIMIT 1")["u"]
    opened = body(record(A, "A v. B", "case", case_uid=case_uid))
    renamed = body(record(A, "A v. B (corrected title)", "case", case_uid=case_uid))
    s.check("a judgment is identified by its id, not by the title it had that day",
            renamed.get("recorded") == "updated" and renamed.get("session_uid") == opened.get("session_uid")
            and renamed.get("title") == "A v. B (corrected title)", renamed.get("recorded"))

    burst_query = f"burst {MARK}"
    answers: list[dict] = []

    def fire():
        answers.append(body(api.as_user(alice).post("/sessions/record", json={
            "title": burst_query, "session_type": "research", "metadata": {"query": burst_query}})))

    threads = [threading.Thread(target=fire) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    s.check("eight records of the same work at once still make one entry",
            len({a.get("session_uid") for a in answers}) == 1
            and sorted(a.get("recorded") for a in answers) == ["created"] + ["updated"] * 7
            and len([r for r in rows_of(alice.id) if r["title"] == burst_query]) == 1,
            sorted(str(a.get("recorded")) for a in answers))

    s.section("…and belongs to whoever did the work, where they did it")
    theirs = body(record(B, query, "research", query=query))
    s.check("another person recording the same search gets an entry of their own",
            theirs.get("recorded") == "created" and theirs.get("session_uid") != one.get("session_uid")
            and theirs.get("user_id") == bob.id)
    in_firm = body(record(AF, query, "research", query=query))
    s.check("the same person in another workspace gets an entry there",
            in_firm.get("recorded") == "created" and in_firm.get("organization_id") == firm.id
            and in_firm.get("matter_id") is None)
    listed_by_boss = body(api.as_user(boss, firm).get("/sessions?limit=100")).get("results", [])
    s.check("which the firm's owner cannot see: outside a matter it is private to its author",
            in_firm.get("session_uid") not in {r["session_uid"] for r in listed_by_boss})
    s.check("nobody sees another person's entry",
            one.get("session_uid") not in {r["session_uid"] for r in body(B.get("/sessions?limit=100"))["results"]}
            and B.get(f"/sessions/{one['session_uid']}").status_code == 404)
    s.check("recording needs a session", api.anonymous().post("/sessions/record", json={
        "title": "x", "session_type": "research", "metadata": {}}).status_code == 401)

    s.section("the request is strict")
    s.check("a matter cannot be attached: this is the person's own history",
            A.post("/sessions/record", json={"title": "x", "session_type": "research", "metadata": {},
                                             "matter_uid": "anything"}).status_code == 422)
    s.check("an unknown kind is refused", record(A, "x", "reserch").status_code == 422)
    s.check("an empty title is refused", record(A, "   ", "research").status_code == 422)
    s.check("a title over the limit is refused", record(A, "x" * 301, "research").status_code == 422)
    s.check("metadata is for describing the work, not carrying it",
            record(A, "x", "research", query="q" * 5000).status_code == 422)
    s.check("POST /sessions validates the kind too",
            A.post("/sessions", json={"title": f"typed {MARK}", "session_type": "not-a-type"}).status_code == 422
            and A.post("/sessions", json={"title": f"typed {MARK}", "session_type": "study"}).status_code == 200)
    s.check("the route names exactly the kinds the service knows",
            sorted(typing.get_args(sessions_router.SessionType)) == sorted(sessions.SESSION_TYPES))
    s.check("filtering by a kind that does not exist is still just empty",
            body(A.get("/sessions?session_type=not-a-type")) == {"results": [], "total": 0, "has_more": False})

    # -------------------------------------------------------------------- list
    s.section("a list says how much there is")
    for i in range(4):
        record(A, f"listed {i} {MARK}", "boolean", query=f"listed {i} {MARK}")
    everything = body(A.get("/sessions?limit=100"))
    page = body(A.get("/sessions?limit=2"))
    s.check("the rows come with a total and whether there are more",
            len(page["results"]) == 2 and page["total"] == len(everything["results"]) and page["has_more"] is True,
            {k: page.get(k) for k in ("total", "has_more")})
    s.check("the total is the count the nav badge asks for", page["total"] == body(A.get("/sessions?count_only=true"))["count"])
    last = body(A.get(f"/sessions?limit=2&offset={page['total'] - 1}"))
    s.check("the last page says it is the last", len(last["results"]) == 1 and last["has_more"] is False, last.get("has_more"))
    s.check("a full list is not marked as having more", everything["has_more"] is False
            and everything["total"] == len(everything["results"]))
    only = body(A.get("/sessions?session_type=boolean&limit=100"))
    s.check("a filtered list counts only what it filters", only["total"] == 4 and len(only["results"]) == 4, only.get("total"))
    stamps = [r["updated_at"] for r in everything["results"]]
    s.check("newest first", stamps == sorted(stamps, reverse=True))
    record(A, query, "research", query=query)
    s.check("work done again goes back to the top",
            body(A.get("/sessions?limit=1"))["results"][0]["session_uid"] == one["session_uid"])

    # ------------------------------------------------------------------ delete
    s.section("an entry can be removed")
    gone_uid = body(record(A, f"to remove {MARK}", "research", query=f"to remove {MARK}"))["session_uid"]
    sid = fetch_one("SELECT id FROM workspace_sessions WHERE session_uid::text = %s", [gone_uid])["id"]
    with db_cursor(commit=True) as cur:
        cur.execute("INSERT INTO workspace_messages (session_id, organization_id, user_id, role, content) "
                    "VALUES (%s, %s, %s, 'user', %s)", [sid, alice.personal_id, alice.id, f"what I asked {MARK}"])
    before = body(A.get("/sessions?count_only=true"))["count"]
    removed = A.delete(f"/sessions/{gone_uid}")
    out = body(removed)
    s.check("DELETE /sessions/{uid} schedules it, and says until when it can come back",
            removed.status_code == 200 and out.get("deleted") is True and out.get("scheduled") is True
            and bool(out.get("purge_after")) and bool(out.get("request_uid")), removed.text[:200])
    s.check("it is gone from the list and the count at once",
            gone_uid not in {r["session_uid"] for r in body(A.get("/sessions?limit=100"))["results"]}
            and body(A.get("/sessions?count_only=true"))["count"] == before - 1)
    s.check("nothing has been destroyed yet",
            fetch_one("SELECT title, retention_state FROM workspace_sessions WHERE id = %s", [sid])
            == {"title": f"to remove {MARK}", "retention_state": "marked_for_deletion"})
    twice = A.delete(f"/sessions/{gone_uid}")
    s.check("deleting it again finds the first delete and changes nothing",
            twice.status_code == 200 and body(twice).get("request_uid") == out.get("request_uid")
            and fetch_one("SELECT count(*) AS n FROM deletion_requests WHERE resource_uid = %s", [gone_uid])["n"] == 1,
            twice.text[:160])
    redo = body(record(A, f"to remove {MARK}", "research", query=f"to remove {MARK}"))
    s.check("doing the work again makes a new entry; it does not bring the deleted one back",
            redo.get("recorded") == "created" and redo.get("session_uid") != gone_uid)
    missing = A.delete("/sessions/00000000-0000-4000-8000-000000000000")
    not_mine = A.delete(f"/sessions/{theirs['session_uid']}")
    s.check("someone else's entry and one that does not exist are refused alike",
            missing.status_code == 404 and (not_mine.status_code, not_mine.text) == (missing.status_code, missing.text),
            (not_mine.status_code, missing.status_code))
    s.check("…and theirs is untouched", fetch_one(
        "SELECT retention_state FROM workspace_sessions WHERE session_uid::text = %s",
        [theirs["session_uid"]])["retention_state"] == "active")

    s.section("…and when its time comes nothing it recorded is kept")
    done = purge_now(gone_uid)
    left = fetch_one("SELECT title, metadata, retention_state FROM workspace_sessions WHERE id = %s", [sid])
    s.check("the removal completes", done.get("state") == "completed", done.get("state"))
    s.check("the title is gone", MARK not in left["title"] and left["retention_state"] == "deleted", left["title"])
    s.check("so is the query it recorded", left["metadata"] == {}, left["metadata"])
    s.check("and its messages", fetch_one("SELECT count(*) AS n FROM workspace_messages WHERE session_id = %s", [sid])["n"] == 0)

    s.section("a legal hold preserves it")
    matter = fx.matter(firm, boss, f"Held matter {MARK}")
    held_session = fx.session(firm, boss, matter=matter)
    held_uid = fetch_one("SELECT session_uid::text AS u FROM workspace_sessions WHERE id = %s", [held_session.id])["u"]
    hold = holds.place(Fixture.principal(boss, firm), title="Preservation notice", matter_uid=matter.uid,
                       reason="A notice was received; this matter must be kept.")
    refused = api.as_user(boss, firm).delete(f"/sessions/{held_uid}")
    s.check("deleting a session in a held matter is refused, and says why",
            refused.status_code == 409 and body(refused).get("detail", {}).get("code") == "legal_hold", refused.text[:200])
    s.check("and it is exactly as it was", fetch_one(
        "SELECT retention_state FROM workspace_sessions WHERE id = %s", [held_session.id])["retention_state"] == "active")
    holds.release(Fixture.principal(boss, firm), hold["uid"], reason="The notice was withdrawn in writing.")

    # ------------------------------------------------------------ purged draft
    s.section("a deleted draft is not linked to")
    draft = fx.artifact(alice.personal_id, alice)
    draft_uid = fetch_one("SELECT artifact_uid::text AS u FROM workspace_artifacts WHERE id = %s", [draft.id])["u"]
    entry = body(record(A, f"Bail application {MARK}", "drafting", artifact_uid=draft_uid))
    shown = next(r for r in body(A.get("/sessions?session_type=drafting"))["results"] if r["session_uid"] == entry["session_uid"])
    s.check("while the draft exists its history entry names it", shown["metadata"].get("artifact_uid") == draft_uid
            and "artifact_removed" not in shown["metadata"])
    deletion.request(Fixture.principal(alice), "artifact", draft_uid, reason="suite")
    shown = next(r for r in body(A.get("/sessions?session_type=drafting"))["results"] if r["session_uid"] == entry["session_uid"])
    single = body(A.get(f"/sessions/{entry['session_uid']}"))
    s.check("once the draft is deleted the entry stops naming it, and says so",
            "artifact_uid" not in shown["metadata"] and shown["metadata"].get("artifact_removed") is True, shown["metadata"])
    s.check("read on its own it says the same", "artifact_uid" not in single["metadata"]
            and single["metadata"].get("artifact_removed") is True, single.get("metadata"))
    s.check("the entry itself is still there, under its title", shown["title"] == f"Bail application {MARK}")
    s.check("nothing was rewritten in storage: this is decided when it is read",
            fetch_one("SELECT metadata FROM workspace_sessions WHERE session_uid::text = %s",
                      [entry["session_uid"]])["metadata"].get("artifact_uid") == draft_uid)

    # --------------------------------------------------------- account deletion
    s.section("a person's history goes with their account, wherever they kept it")
    carol = fx.user("Carol")
    fx.member(firm, carol, "junior_lawyer")
    C, CF = api.as_user(carol), api.as_user(carol, firm)
    EACH = 120
    for i in range(EACH):
        record(C, f"own search {i} {MARK}", "research", query=f"own search {i} {MARK}")
        record(CF, f"firm search {i} {MARK}", "boolean", query=f"firm search {i} {MARK}")
    firm_matter = fx.matter(firm, boss, f"Carol's firm matter {MARK}")
    fx.assign(firm, firm_matter, carol, "drafter")
    in_matter = fx.session(firm, carol, matter=firm_matter)
    s.check(f"fixture: {EACH} entries in her own workspace and {EACH} in the firm's",
            len(rows_of(carol.id, org=carol.personal_id)) == EACH
            and len([r for r in rows_of(carol.id, org=firm.id) if r["matter_id"] is None]) == EACH)
    closed = C.request("DELETE", "/account", json={"password": PASSWORD})
    s.check("she deletes her account", closed.status_code == 200, closed.text[:160])
    row = fetch_one("SELECT id FROM account_deletions WHERE user_id = %s ORDER BY id DESC LIMIT 1", [carol.id])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE account_deletions SET purge_after = NOW() - INTERVAL '1 minute' WHERE id = %s", [row["id"]])
    started = time.time()
    outcome = account_deletion.execute(int(row["id"]))
    took = time.time() - started
    print(f"        (removing an account with {2 * EACH} history entries took {took:.1f}s)")
    s.check("the removal completes", outcome.get("state") == "completed", outcome.get("state"))
    s.check("…in reasonable time for that much history", took < 180, f"{took:.1f}s")
    after = rows_of(carol.id)
    private = [r for r in after if r["matter_id"] is None]
    s.check("every entry of her own history is emptied, in her workspace and in the firm's",
            len(private) == 2 * EACH and all(r["retention_state"] == "deleted" and r["metadata"] == {}
                                             and MARK not in r["title"] for r in private),
            [(r["organization_id"], r["retention_state"]) for r in private if r["retention_state"] != "deleted"][:3])
    s.check("no query she typed is left anywhere in the table", fetch_one(
        "SELECT count(*) AS n FROM workspace_sessions WHERE user_id = %s AND (title LIKE %s OR metadata::text LIKE %s)",
        [carol.id, f"%search%{MARK}%", f"%search%{MARK}%"])["n"] == 0)
    kept = next(r for r in after if r["id"] == in_matter.id)
    s.check("the session inside the firm's matter is the firm's, and stays", kept["retention_state"] == "active", kept["retention_state"])
    step = fetch_one("SELECT detail FROM account_deletion_steps WHERE deletion_id = %s AND step = 'personal_records' "
                     "ORDER BY id DESC LIMIT 1", [row["id"]])
    s.check("the record of the removal counts what was removed elsewhere, and holds no content",
            (step or {}).get("detail", {}).get("history_elsewhere") == EACH and MARK not in str(step), (step or {}).get("detail"))
    s.check("other people's history is untouched",
            fetch_one("SELECT retention_state FROM workspace_sessions WHERE session_uid::text = %s",
                      [theirs["session_uid"]])["retention_state"] == "active"
            and fetch_one("SELECT retention_state FROM workspace_sessions WHERE session_uid::text = %s",
                          [one["session_uid"]])["retention_state"] == "active")
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
