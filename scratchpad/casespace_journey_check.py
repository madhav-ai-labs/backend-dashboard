"""The CaseSpace specification's own journey (§53), end to end.

    python Backend/scratchpad/casespace_journey_check.py

A lawyer creates "Rohan Kumar — Anticipatory Bail", uploads the papers, reviews
what Madhav read, asks for a draft and is asked only what is missing, records a
hearing from a note, uploads the order, is shown a potential contradiction
between the order and a witness statement, researches a question the matter
raises, and asks for a later draft that already knows all of it.

Every step goes through the real routes, as a lawyer's requests would. The
model is scripted, so what is tested is that each part hands the next what it
should: this is the suite for the seams between the workstreams.

Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import re
from datetime import date, timedelta

from authz_fixture import Fixture, Suite
from authz_http import Api, body
from casespace_fixture import pdf

from Backend.config import get_settings
from Backend.db import execute, fetch_all, fetch_one
from Backend.llm import adapter, governance
from Backend.orchestration import runtime
from Backend.orchestration.breakers import reset_breakers
from Backend.orchestration.health import HealthRegistry, set_health

s = Suite("casespace journey")
fx = Fixture()
api = Api()
settings = get_settings()
original = {k: getattr(settings, k) for k in ("llm_local_models",)}
real_local, real_external = adapter._stream_ollama, adapter._stream_fallback
real_local_blocking = adapter._call_ollama_blocking
set_health(HealthRegistry(persist=False))
prompts: list[str] = []
external_calls: list[str] = []

today = date.today()
HEARD = today - timedelta(days=5)
NEXT = today + timedelta(days=16)


def long(d: date) -> str:
    return f"{d.day} {d:%B} {d.year}"


INCIDENT = "The incident took place near Saket Metro Station"
PAPERS = {
    "FIR 118 of 2026.pdf": ("fir", "FIRST INFORMATION REPORT. FIR No. 118/2026, P.S. Saket, registered under Sections "
                                   "420 and 406 IPC. The complainant Suresh Mehta states that the accused Rohan "
                                   "Kumar took Rs 40 lakh on a promise to sell land. The FIR was registered on "
                                   "12 March 2026."),
    "Complaint.pdf": (None, "COMPLAINT. The complainant Suresh Mehta states that he paid the money in two parts."),
    "Chargesheet.pdf": ("charge_sheet", "CHARGE SHEET. Investigation is complete. The accused Rohan Kumar is charged "
                                        "under Sections 420 and 406 IPC. Inspector Anil Rawat is the Investigating "
                                        "Officer."),
    "Medical report.pdf": (None, "MEDICAL REPORT. The complainant was examined on 11 March 2026. No injury was found."),
    "Witness statement.pdf": (None, f"STATEMENT OF WITNESS. {INCIDENT} on 10 March 2026 at 8:30 PM, as the witness "
                                    "Mahesh Verma states."),
}
#: Who the papers name, and the role each paper gives them. The alternatives for
#: the investigating officer are both honest readings of "Inspector Anil Rawat is
#: the Investigating Officer": `ROLE_CUES` offers either, and which one a model
#: picks is not a fact about this product.
PAPER_ROLES: dict[str, set[str]] = {
    "Suresh Mehta": {"complainant"},
    "Rohan Kumar": {"accused"},
    "Inspector Anil Rawat": {"investigating_officer", "police_officer"},
    "Mahesh Verma": {"witness"},
}
NAMED_IN_PAPERS = frozenset(PAPER_ROLES)
#: How many of them a run must read. **Deliberately low**: this is here to catch
#: reading having stopped working, not to grade it. The figure that measures how
#: well a document is read is `scripts/extraction_benchmark.py`, which reports
#: precision and recall per field and splits rule from model. A floor set near
#: the canned path's four would fail on a real model's ordinary variation, which
#: is the fault this split exists to remove.
PEOPLE_FLOOR = 2

ORDER = (f"IN THE HIGH COURT OF DELHI AT NEW DELHI. ORDER dated {long(HEARD)}. Heard. Opposing counsel seeks time. "
         f"The matter is listed on {long(NEXT)}. It is noted that {INCIDENT[4:]} on 10 March 2026 at 9:15 PM "
         "according to the status report.")
DRAFT = ("IN THE HIGH COURT OF DELHI\n\nMOST RESPECTFULLY SHOWETH:\n\n## Facts\n\nThe applicant apprehends arrest.\n\n"
         "## Grounds\n\nThe applicant has cooperated.\n\n## Prayer\n\nIt is prayed that anticipatory bail be granted."
         "\n\n## Verification\n\nVerified at Delhi.")


def label(prompt: str, needle: str) -> str | None:
    m = re.search(r"\[(D\d+)\][^\n]*\n[^\n]*" + re.escape(needle), prompt)
    return m.group(1) if m else None


def answer(prompt: str) -> str:
    if "Below are passages from ONE document" not in prompt:
        return DRAFT
    lines: list[str] = []
    if d := label(prompt, "took Rs 40 lakh"):
        lines += [f"FIELD complainant | VALUE Suresh Mehta | SOURCE {d}", f"FIELD accused | VALUE Rohan Kumar | SOURCE {d}",
                  f"FIELD fir_date | VALUE 12 March 2026 | SOURCE {d}",
                  f"PERSON Suresh Mehta | ROLE complainant | SOURCE {d}", f"PERSON Rohan Kumar | ROLE accused | SOURCE {d}"]
    if d := label(prompt, "is the Investigating"):
        lines += [f"PERSON Inspector Anil Rawat | ROLE investigating_officer | SOURCE {d}",
                  f"FIELD case_stage | VALUE Investigation is complete | SOURCE {d}"]
    if d := label(prompt, "at 8:30 PM"):
        lines += [f"EVENT 10 March 2026 | TIME 8:30 PM | WHAT {INCIDENT} | SOURCE {d}",
                  f"PERSON Mahesh Verma | ROLE witness | SOURCE {d}"]
    if d := label(prompt, "at 9:15 PM"):
        lines += [f"EVENT 10 March 2026 | TIME 9:15 PM | WHAT {INCIDENT} | SOURCE {d}"]
    return "\n".join(lines) or "NOTHING"


def local(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
    prompts.append(user_prompt)
    yield answer(user_prompt)


def local_blocking(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
    return "".join(local(settings_, system_prompt, user_prompt, preset=preset, max_tokens=max_tokens))


def external(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
    external_calls.append(user_prompt)
    yield DRAFT


def drain(org) -> list[tuple[str, str]]:
    """Run this firm's jobs here until the pipelines have nothing left.

    The loop waits for work that has not been queued **yet**.

    A pipeline's successor is inserted as `created` and only becomes `queued`
    once its predecessor commits (measured: an upload makes `documents.extract`
    queued and `documents.timeline`, `documents.issues`, `documents.finalise`
    and `casespace.scan_document` created). Selecting only `queued` and
    breaking on the first empty result therefore ended the drain while four
    concurrent pipelines still had work in `created` — so the people, the
    timeline and the contradiction were asserted against a matter nothing had
    finished reading. That is why this suite failed differently on each run.

    Claiming a `created` job directly would run it out of order, so instead the
    loop gives the pipeline a moment to queue it and only stops when nothing is
    left in a non-terminal state.
    """
    import time

    ran: set[int] = set()
    out = []
    for _ in range(120):
        rows = [r for r in fetch_all("SELECT id, operation FROM orch_jobs WHERE organization_id = %s "
                                     "AND status = 'queued' ORDER BY id", [org.id]) if r["id"] not in ran]
        if not rows:
            pending = fetch_all(
                "SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s "
                "AND status IN ('created', 'queued', 'retrying', 'running')", [org.id])[0]["n"]
            if not pending:
                break
            time.sleep(0.25)   # a successor is still being queued by its predecessor
            continue
        for row in rows:
            ran.add(row["id"])
            reset_breakers()
            out.append((row["operation"], runtime.execute_job(row["id"], "journey")))
    return out


def st(response) -> int:
    return response.status_code


def field(view: dict, key: str) -> dict | None:
    for group in view.get("groups", []):
        for f in group["fields"]:
            if f["key"] == key:
                return f
    return None


def upload(client, matter_uid: str, name: str, text: str, kind: str | None) -> str:
    r = client.post(f"/documents/upload?matter_uid={matter_uid}", files={"file": (name, pdf([text]), "application/pdf")})
    uid = r.json()["document_uid"]
    if kind:
        client.patch(f"/documents/{uid}", json={"document_type": kind})
    return uid


def draft_prompt() -> str:
    return next(p for p in reversed(prompts) if "Below are passages from ONE document" not in p)


try:
    adapter._stream_ollama, adapter._stream_fallback = local, external
    adapter._call_ollama_blocking = local_blocking
    settings.llm_local_models = ""
    alice = fx.user("Alice")
    firm = fx.firm("Chambers", owner=alice)
    A = api.as_user(alice, firm)

    # ------------------------------------------------------------ create
    s.section("a lawyer creates the CaseSpace")
    r = A.post("/workspaces", json={"title": f"Rohan Kumar — Anticipatory Bail {fx.run}",
                                    "court_name": "Delhi High Court", "case_number": "CRL.A. 442/2024",
                                    "client_name": "Rohan Kumar"})
    M = body(r)["matter_uid"]
    base, R = f"/casespace/{M}", f"/casespace/{M}/research"
    other = body(A.post("/workspaces", json={"title": f"An unrelated matter {fx.run}"}))["matter_uid"]
    ctx = A.get(f"{base}/context").json()
    s.check("what was typed at creation is the matter's context already, as the lawyer's own statement",
            st(r) == 200 and field(ctx, "court")["value"]["value"] == "Delhi High Court"
            and field(ctx, "client")["value"]["value"] == "Rohan Kumar"
            and field(ctx, "case_number")["value"]["value"] == "CRL.A. 442/2024"
            and field(ctx, "court")["value"]["status"] in ("user_provided", "user_confirmed"), field(ctx, "court"))
    A.put(f"{base}/context/provisions", json={"value": "Section 438 CrPC"})

    # ------------------------------------------------------------ upload
    s.section("the papers are uploaded and read")
    docs = {name: upload(A, M, name, text, kind) for name, (kind, text) in PAPERS.items()}
    ended = drain(firm)
    # What matters is where the work ended up, not which loop ran it.
    #
    # This used to require every `drain` result to read "succeeded", and it was
    # flaky for a reason that is not a defect: four papers are uploaded at once,
    # so four pipelines run together, and finishing one pipeline's job can
    # advance another and complete a job this loop had already selected as
    # queued. `store.claim` then refuses it — correctly, it is no longer
    # queued — and the drain reports `not_claimed` for work that is **already
    # done**. With one document (measured) nothing overlaps and every result
    # reads "succeeded"; with four, between two and five of them did not, and
    # the suite failed while the product had done everything asked of it.
    #
    # So: assert the outcome. Every extraction succeeded, and nothing failed.
    # A job that genuinely fails still fails this check, which is the point.
    final = fetch_all("SELECT operation, status FROM orch_jobs WHERE organization_id = %s",
                      [firm.id])
    extracts = [r for r in final if r["operation"] == "documents.extract"]
    broken = [(r["operation"], r["status"]) for r in final
              if r["status"] in ("failed", "dead", "cancelled")]
    unread = [(r["operation"], r["status"]) for r in extracts if r["status"] != "succeeded"]
    s.check("every upload was processed, scanned and read",
            bool(ended) and len(extracts) == len(PAPERS) and not unread and not broken,
            {"extracts": len(extracts), "expected": len(PAPERS),
             "not succeeded": unread, "failed": broken})
    ctx = A.get(f"{base}/context").json()
    s.check("the CaseSpace now has candidate details, each marked as read by Madhav and sourced to its page",
            field(ctx, "fir_number")["value"]["value"] == "118/2026"
            and field(ctx, "fir_number")["value"]["status"] == "extracted"
            and field(ctx, "fir_number")["value"]["source"]["document_uid"] == docs["FIR 118 of 2026.pdf"]
            and field(ctx, "police_station")["value"]["value"] == "Saket"
            and {v["value"] for v in field(ctx, "provisions")["value"]} >= {"Section 420 IPC", "Section 406 IPC"},
            field(ctx, "fir_number"))
    # ⚠️ **`fir_date` was in the assertion above and does not belong there.**
    # Everything else in it is read by `extraction.rule_candidates` — exact
    # patterns, the same answer every run — while the FIR's date is read by the
    # model. One assertion over both meant a model's bad day failed a claim
    # about regular expressions, and the figure to judge the model by is
    # `scripts/extraction_benchmark.py`, not this suite.
    fir_date = field(ctx, "fir_date")
    s.check("and the FIR's date, which the model reads rather than a rule",
            (fir_date.get("value") or {}).get("normalised") == "2026-03-12", fir_date.get("value"))
    people = {p["name"]: p for p in A.get(f"{base}/entities").json()["results"]}
    read_named = NAMED_IN_PAPERS & set(people)
    # ⚠️ **Two claims, split because one is about the code and one is about the
    # model.** This was a single assertion requiring all four names, so a real
    # model returning three failed it — and a failure a rerun turns green says
    # nothing about a regression. What the code guarantees is that nothing is
    # invented, that everything read is marked unconfirmed, and that a person it
    # does read carries the role the paper gives them. How many of the four a
    # local model finds is yield, reported against a floor.
    # ⚠️ **With Ollama down the canned path returns all four**, which is why
    # this suite used to look healthier on a *worse* environment.
    s.check("nothing is read into the matter that the papers do not name, and none of it is confirmed",
            set(people) <= NAMED_IN_PAPERS
            and all(p["status"] == "suggested" and p["roles"] for p in people.values()),
            sorted(set(people) - NAMED_IN_PAPERS) or sorted(people))
    s.check(f"its people, each in the role a paper gives them, as suggestions "
            f"(model read {len(read_named)} of {len(NAMED_IN_PAPERS)}, floor {PEOPLE_FLOOR})",
            len(read_named) >= PEOPLE_FLOOR
            and all(set(people[n]["roles"]) & PAPER_ROLES[n] for n in read_named),
            {n: people[n]["roles"] for n in sorted(read_named)})
    tl = A.get(f"{base}/timeline").json()
    # The assembly is the deterministic half — given records and dated details,
    # the timeline puts them in order and sources each one. What the model
    # contributes is which entries exist at all, so that is the claim below it.
    s.check("the timeline assembles what is dated, each entry carrying where it came from",
            bool(tl["entries"]) and all(e.get("source") for e in tl["entries"] if e.get("date_iso")),
            len(tl["entries"]))
    s.check("and a timeline: the incident from the witness statement, with its time, and the FIR's date "
            "(both read by the model)",
            any(e["type"] == "event" and e["date_iso"] == "2026-03-10" and e["time"] == "8:30 PM"
                and e["source"]["document_uid"] == docs["Witness statement.pdf"] for e in tl["entries"])
            and any(e["type"] == "detail" and e.get("field_key") == "fir_date" for e in tl["entries"]),
            [(e["type"], e["date_iso"], e.get("time")) for e in tl["entries"]])
    over = A.get(f"{base}/overview").json()
    s.check("the overview says what is waiting to be confirmed, in a sentence",
            any("read from documents" in a["text"] and "not been confirmed" in a["text"] for a in over["attention"])
            and over["documents"]["total"] == 5, [a["text"] for a in over["attention"]])

    s.section("the lawyer reviews and confirms what matters")
    fir = field(ctx, "fir_number")["value"]
    A.post(f"{base}/facts/{fir['fact_uid']}/confirm")
    A.post(f"{base}/entities/{people['Suresh Mehta']['entity_uid']}/confirm")
    A.put(f"{base}/context/respondent", json={"value": "State (NCT of Delhi)"})
    ctx = A.get(f"{base}/context").json()
    s.check("a confirmed detail keeps its source and says who confirmed it",
            field(ctx, "fir_number")["value"]["status"] == "user_confirmed"
            and field(ctx, "fir_number")["value"]["source"]["document_uid"] == docs["FIR 118 of 2026.pdf"]
            and field(ctx, "fir_number")["value"]["confirmed_by"] == alice.name)

    # ------------------------------------------------------------ drafting
    s.section("“Draft an anticipatory bail application.”")
    before = len(prompts)
    ready = A.post(f"{base}/drafting/readiness", json={"draft_type": "bail_anticipatory"}).json()
    s.check("Madhav already knows the case: client, court, FIR, police station and sections are not asked for",
            {k["need"] for k in ready["known"]} >= {"party", "opposite_party", "court", "fir_number",
                                                    "police_station", "provisions"}, [k["need"] for k in ready["known"]])
    s.check("it asks only for what is missing: the custody or arrest status",
            [(m["need"], m["question"]) for m in ready["missing"]]
            == [("custody", "What is the current custody or arrest status?")]
            and "I'm missing the custody / arrest status, which is needed for this draft." in ready["summary"]
            and len(prompts) == before, (ready["missing"], ready["summary"]))
    r = A.post("/drafting/generate", json={
        "draft_type": "bail_anticipatory", "title": "Anticipatory bail application", "matter_uid": M,
        "use_evidence": False,
        "instructions": "Draft an anticipatory bail application. No arrest yet. Notice under Section 41A CrPC was "
                        "issued."})
    made = body(r)
    prompt = draft_prompt()
    s.check("the draft is written from the matter: its recorded details and its own papers are in front of the model",
            st(r) == 200 and made["matter_context"]["used"] is True and made["matter_context"]["facts"] >= 8
            and "FIR number: 118/2026 — User-confirmed" in prompt and "RECORDED FACTS" in prompt
            and "Petitioner / Applicant / Plaintiff / Claimant: Rohan Kumar" in prompt
            and "Court: Delhi High Court" in prompt, (st(r), made.get("matter_context")))
    offers = {u["field_key"]: u for u in made["context_updates"]}
    s.check("the answer was used for the draft, and Madhav proposes adding it to the CaseSpace",
            "custody_status" in offers and offers["custody_status"]["value"] == "No arrest yet"
            and offers["custody_status"]["message"].startswith("This appears to be new for the CaseSpace")
            and field(A.get(f"{base}/context").json(), "custody_status") is None, made["context_updates"])
    A.post(f"{base}/proposals/{offers['custody_status']['proposal_uid']}/accept")
    again = A.post(f"{base}/drafting/readiness", json={"draft_type": "bail_anticipatory"}).json()
    s.check("the lawyer confirms, and the next draft does not ask again",
            again["missing"] == [] and again["ready"] is True
            and "custody" in {k["need"] for k in again["known"]}, again["summary"])
    first_draft = made["artifact"]["artifact_uid"]

    # ------------------------------------------------------------ hearing
    s.section("a hearing, and what happened at it")
    hearing = A.post(f"{base}/records", json={"kind": "hearing", "title": "Hearing", "date": long(HEARD)}).json()
    note = (f"Opposing counsel sought time. Court granted two weeks. Next hearing {NEXT.day} {NEXT:%B}. "
            "We were directed to file written submissions.")
    pre = A.post(f"{base}/hearings/{hearing['record_uid']}/outcome/preview", json={"text": note}).json()
    s.check("the lawyer's note is laid out: adjourned, the next date, the direction, a task for our side",
            pre["state"] == "adjourned" and pre["next_date_iso"] == NEXT.isoformat()
            and pre["directions"] == ["We were directed to file written submissions."]
            and len(pre["tasks"]) == 1 and pre["saved"] is False, pre)
    done = A.post(f"{base}/hearings/{hearing['record_uid']}/outcome", json={
        "outcome": "Opposing counsel sought time; two weeks granted.", "state": pre["state"],
        "directions": pre["directions"], "next_date": pre["next_date"],
        "tasks": [{"title": "Prepare written submissions"}], "base_version": hearing["version"]}).json()
    over = A.get(f"{base}/overview").json()
    s.check("the lawyer confirms, and the overview shows the next hearing and the task pending",
            over["next_hearing"]["date_iso"] == NEXT.isoformat() and over["last_hearing"]["record_uid"]
            == hearing["record_uid"] and over["tasks"]["open"] == 1 and done["tasks_created"], over["tasks"])
    tl = A.get(f"{base}/timeline").json()
    s.check("the hearing, the next hearing and the task are on the timeline without being entered twice",
            sum(1 for e in tl["entries"] if e["type"] == "hearing") == 2
            and any(e["type"] == "task" and e["title"] == "Prepare written submissions"
                    and e["date_iso"] == NEXT.isoformat() for e in tl["entries"]))
    s.check("and on the calendar the lawyer already uses",
            fetch_one("SELECT count(*) AS n FROM workspace_events e JOIN workspace_matters m ON m.id = e.matter_id "
                      "WHERE m.matter_uid::text = %s AND e.event_type = 'hearing'", [M])["n"] == 2)

    # ------------------------------------------------------------ the order
    s.section("the order is uploaded")
    order_uid = upload(A, M, "Order.pdf", ORDER, "court_order")
    ended = drain(firm)
    orders = A.get(f"{base}/records", params={"kind": "order"}).json()["results"]
    order = A.get(f"{base}/records/{orders[0]['record_uid']}").json() if orders else {}
    s.check("Madhav links it to the hearing of its date",
            len(orders) == 1 and order["date_iso"] == HEARD.isoformat()
            and ("made_at", hearing["record_uid"]) in [(x["relation"], x["other"]["uid"]) for x in order["links"]],
            order.get("links"))
    nxt = field(A.get(f"{base}/context").json(), "next_hearing_date")
    s.check("and finds the same next date: the two sources agree, and nothing is in conflict",
            nxt["state"] == "known" and nxt["value"]["normalised"] == NEXT.isoformat()
            and len(nxt["values"]) == 2 and any(a["sources"] == 2 for a in nxt["agreement"]), nxt.get("agreement"))
    review = A.get(f"{base}/contradictions").json()
    found = review["contradictions"]
    # ⚠️ **Everything from here to the end of the research section is downstream
    # of what a model read, and it used to CRASH rather than fail when the model
    # had not read both incident times.** The fallback was `{"data": {}}`, which
    # covers the `c["data"][…]` reads but not `c["kind_label"]` — and that one
    # has no `len(found) == 1` in front of it to short-circuit, so an empty list
    # raised `KeyError: 'kind_label'` and took **every later assertion in the
    # suite** with it, including the cleanup check. A model that finds no
    # contradiction is a legitimate outcome of a non-deterministic read: it must
    # cost the assertions that depend on it and nothing else.
    c = found[0] if found else {}
    data = c.get("data") or {}
    side_a, side_b = (data.get("a") or {}), (data.get("b") or {})
    s.check("it notices the order gives the incident a different time from the witness statement",
            len(found) == 1 and c.get("state") == "potential" and data.get("dimension") == "time"
            and {side_a.get("value"), side_b.get("value")} == {"8:30 PM", "9:15 PM"}, found)
    s.check("and calls it a potential contradiction, with both sources to open",
            c.get("kind_label") == "Potential contradiction"
            and {side_a.get("document_uid"), side_b.get("document_uid")}
            == {docs["Witness statement.pdf"], order_uid} and side_a.get("page") == 1
            and data.get("why_same"), data or "no contradiction was read")
    if c.get("record_uid"):
        A.patch(f"{base}/records/{c['record_uid']}", json={"state": "revisit",
                                                           "data": {"explanation": "Check the status report."}})

    # ------------------------------------------------------------ research
    s.section("research that starts from the matter")
    # This section asks a question *about the contradiction*, so it cannot run
    # without one. It is skipped rather than crashed, and the skip is recorded
    # as a failure with its reason — a silently skipped assertion would make a
    # thinner run look like a cleaner one.
    # `cites` is read by the later-draft section too, so both are given an
    # empty shape here rather than only inside the branch that fills them —
    # a NameError there would be the same whole-run loss in a new place.
    took: dict = {}
    cites: dict = {"case_citations": []}
    if not c.get("record_uid"):
        why = "skipped: the model read no contradiction to ask about"
        s.check("the potential contradiction offers a research question about the law, and a search answers it "
                "with coverage", False, why)
        s.check("a saved authority is ready to travel to a draft, as the lawyer's proposition", False, why)
    else:
        sug = A.post(f"{R}/suggest", json={"type": "record", "uid": c["record_uid"]}).json()
        took = A.post(f"{R}/suggest/accept", json={"question": sug["suggestions"][0]["question"],
                                                   "source": {"type": "record", "uid": c["record_uid"],
                                                              "label": "Potential contradiction"}}).json()
        found = A.post(f"{R}/search", json={"query": "material contradiction in time of incident between witnesses",
                                            "question_uid": took["question_uid"],
                                            "options": {"use_meaning": False}}).json()
        s.check("the potential contradiction offers a research question about the law, and a search answers it "
                "with coverage",
                "discrepancy in the time" in took["question"]
                and not re.search(r"Saket|8:30|9:15|Rohan", took["question"])
                and found["results"]
                and "high_court_judgments" in {n["source"] for n in found["coverage"]["not_searched"]},
                took["question"])
        kept = A.post(f"{R}/saved", json={"kind": "authority", "case_uid": found["results"][0]["case_uid"],
                                          "question_uid": took["question_uid"], "stance": "supporting",
                                          "proposition": "Minor discrepancies in time do not discredit a witness."
                                          }).json()
        cites = A.post(f"{R}/for-draft", json={"item_uids": [kept["item_uid"]], "acknowledge": True}).json()
        s.check("a saved authority is ready to travel to a draft, as the lawyer's proposition",
                "Minor discrepancies in time do not discredit a witness." in cites["case_citations"])

    # ------------------------------------------------------------ the later draft
    s.section("“Update the written submissions based on the latest order.”")
    ready = A.post(f"{base}/drafting/readiness", json={"draft_type": "bail_anticipatory"}).json()
    s.check("nothing is asked: the intake is not restarted", ready["missing"] == [] and ready["ready"] is True)
    r = A.post("/drafting/generate", json={
        "draft_type": "bail_anticipatory", "title": "Written submissions", "matter_uid": M, "use_evidence": False,
        "case_citations": cites["case_citations"],
        "instructions": "Update the written submissions based on the latest order of the High Court listing the matter."})
    later = body(r)
    prompt = draft_prompt()
    s.check("the later draft has the original context, the hearing's dates, and the new order in front of it",
            st(r) == 200 and "FIR number: 118/2026" in prompt and "Custody status: No arrest yet" in prompt
            and f"Next hearing: " in prompt and "Last hearing: " in prompt
            and re.search(r"\[D\d+\] Order\.pdf, page 1", prompt) and "Opposing counsel seeks time" in prompt,
            (st(r), later.get("matter_context")))
    s.check("and the authority the lawyer saved, with their proposition",
            "Minor discrepancies in time do not discredit a witness." in prompt)
    drafts = {d["artifact_uid"]: d for d in A.get(f"{base}/drafts").json()["results"]}
    s.check("both drafts are the matter's, each remembering what it was built on",
            {first_draft, later["artifact"]["artifact_uid"]} <= set(drafts)
            and all(d["context"]["used"] for d in drafts.values())
            and drafts[later["artifact"]["artifact_uid"]]["context"]["facts"]
            > drafts[first_draft]["context"]["facts"], {k[:8]: v["context"] for k, v in drafts.items()})

    # ------------------------------------------------------------ the whole
    s.section("the whole matter, afterwards")
    rows = A.get(f"{base}/history", params={"limit": 100}).json()["results"]
    hist = [x["summary"] for x in rows]
    s.check("Case History tells the journey in order of what was done",
            {"CaseSpace created", "Document uploaded", "FIR number confirmed", "Hearing added",
             "Hearing outcome recorded", "Order added", "Potential contradiction identified",
             "Potential contradiction marked to revisit", "A proposal accepted"} <= set(hist), sorted(set(hist)))
    made_rows = [x for x in rows if x["summary"] == "Draft created from this matter's details"]
    s.check("including the two drafts, each linked to its draft, and the research: asked, searched, saved, carried",
            {x["artifact_uid"] for x in made_rows} == {first_draft, later["artifact"]["artifact_uid"]}
            and all(x["kind"] == "drafts" for x in made_rows)
            and {"Research question added", "Research search run", "Saved to research",
                 "Research carried into the matter"} <= set(hist)
            and any(x["kind"] == "research" and x["question_uid"] == took.get("question_uid") for x in rows),
            sorted(set(hist)))
    told = fetch_all("SELECT e.metadata FROM audit_events e JOIN workspace_matters m ON m.id = e.matter_id "
                     "WHERE m.matter_uid::text = %s AND e.event_type IN ('MATTER_RESEARCH', 'MATTER_DRAFT_CHANGED')", [M])
    s.check("and what the history keeps of them is counts and ids: no question, no title, no proposition",
            told and not re.search(r"discrepanc|Minor|witness|bail|Rohan|submissions", str([t["metadata"] for t in told]),
                                   re.IGNORECASE), [t["metadata"] for t in told][:4])
    found = A.get(f"{base}/search", params={"q": "written submissions"}).json()
    s.check("one search of the matter finds the task, the hearing's direction and the draft",
            {"task", "draft"} <= {h["type"] for h in found["exact"]}, [(h["type"], h["title"]) for h in found["exact"]])
    s.check("nothing left this deployment at any point", not external_calls)
    theirs = A.get(f"/casespace/{other}/context").json()
    s.check("and the unrelated matter knows none of it",
            theirs["counts"]["fields"] <= 1 and A.get(f"/casespace/{other}/records").json()["total"] == 0
            and A.get(f"/casespace/{other}/research").json()["header"]["searches"] == 0
            and A.get(f"/casespace/{other}/search", params={"q": "Saket"}).json()["counts"]["exact"] == 0, theirs["counts"])

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    adapter._stream_ollama, adapter._stream_fallback = real_local, real_external
    adapter._call_ollama_blocking = real_local_blocking
    for key, value in original.items():
        setattr(settings, key, value)
    governance.clear_matter_marker()
    reset_breakers()
    set_health(None)
    execute("DELETE FROM operation_stats WHERE operation LIKE %s", ["casespace.%"])
    s.finish(fx)
