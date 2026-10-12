"""What a matter says, how each thing is known, and what happens when sources disagree.

    python Backend/scratchpad/casespace_context_check.py

* the context: a matter created with a title has fields with a source from the
  first moment; nothing is required; a value carries its source, its status and
  who recorded it; the same date written three ways is one date;
* conflicts: a differing value makes the field conflicting and gives it no
  value until a lawyer chooses, keeps both with a reason, or dismisses it; a
  settled conflict reopens when a new differing value arrives;
* corrections: stating a new value marks the old one outdated and keeps it;
  nothing is edited in place;
* the matter row's own fields move both ways, with a history either way;
* reach: a value read from a document is shown only to someone who may read
  that document; another matter's document cannot be named as a source;
* the update engine: records what the papers say, proposes what would
  contradict a lawyer or came from somewhere informal, skips what it has been
  told before; a proposal changes nothing until accepted, and can be corrected;
* Case History: who, what, when, in order — never a value, never a refusal;
* deletion: a deleted document takes its passages and its unconfirmed values;
  a confirmed value stays, marked as having lost its source.

Real routes, authentication on. No model. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import Fixture, Suite
from authz_http import Api, body

from Backend.authz import resources as res
from Backend.authz.principal import acting_as
from Backend.casespace import context as cs_context, engine, facts, retention as cs_retention, scope as cs_scope
from Backend.casespace.facts import Candidate
from Backend.db import fetch_all, fetch_one
from Backend.llm import governance

s = Suite("casespace context")
fx = Fixture()
api = Api()


def st(response) -> int:
    return response.status_code


def code(response) -> str | None:
    detail = (body(response) or {}).get("detail") if isinstance(body(response), dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def field(view: dict, key: str) -> dict | None:
    for group in view.get("groups", []):
        for f in group["fields"]:
            if f["key"] == key:
                return f
    return None


try:
    alice, bob, carol, pat, erin = (fx.user(n) for n in ("Alice", "Bob", "Carol", "Pat", "Erin"))
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    fx.member(firm_a, pat, "junior_lawyer")
    A, B, C, P, E = (api.as_user(u, o) for u, o in ((alice, firm_a), (bob, firm_a), (carol, firm_a),
                                                    (pat, firm_a), (erin, firm_b)))
    anon = api.anonymous()

    # ------------------------------------------------------------ creation
    s.section("a matter has context from the moment it exists")
    created = A.post("/workspaces", json={"title": f"Rohan Kumar v State {fx.run}", "court_name": "Delhi High Court",
                                          "case_number": "CRL.A. 442/2024"})
    s.check("a matter is created with three details and no questionnaire", st(created) == 200, body(created))
    M = created.json()["matter_uid"]
    m1 = res.matter(M)
    fx.assign(firm_a, m1, bob, "drafter")
    fx.assign(firm_a, m1, carol, "drafter")
    m2 = fx.matter(firm_a, alice, "Other matter")
    doc1 = fx.document(firm_a, alice, matter=m1, text="FIR. The accused was arrested on 14 March 2026.")
    doc2 = fx.document(firm_a, alice, matter=m1, text="Order. The arrest was effected on 16 March 2026.")
    doc_priv = fx.document(firm_a, alice, matter=m1, text="Privileged note on custody.", classification="privileged")
    doc_other = fx.document(firm_a, alice, matter=m2, text="Another client's paper.")
    base = f"/casespace/{M}"

    view = A.get(f"{base}/context").json()
    court = field(view, "court")
    s.check("what was typed at creation is already a field, with a source",
            court and court["state"] == "known" and court["value"]["value"] == "Delhi High Court"
            and court["value"]["status"] == "user_provided" and court["value"]["status_label"] == "User-provided"
            and court["value"]["source"]["label"] == "Entered when the matter was created", court)
    s.check("and says it lives on the matter record", court["on_matter_record"] is True)
    s.check("who recorded it, and when", court["value"]["created_by"] and court["updated_at"])
    s.check("nothing else is known, and nothing else was required",
            "arrest_date" in view["unknown"] and field(view, "arrest_date") is None
            and view["counts"] == {"fields": 3, "conflicting": 0, "unconfirmed": 0}, view["counts"])
    catalogue = A.get("/casespace/fields").json()
    s.check("the catalogue lists the fields in groups, none of them required",
            [g["group"] for g in catalogue["groups"]][:3] == ["identity", "court", "parties"]
            and all("required" not in f for g in catalogue["groups"] for f in g["fields"]))

    # ------------------------------------------------------------ a value and its source
    s.section("a value carries where it came from")
    r = A.put(f"{base}/context/arrest_date", json={"value": "14 March 2026", "source": {
        "document_uid": doc1.uid, "page": 2, "quote": "The accused was arrested on 14 March 2026."}})
    f = body(r)
    s.check("a lawyer states the arrest date, naming the document and page",
            st(r) == 200 and f["state"] == "known" and f["value"]["value"] == "14 March 2026", f)
    v = f["value"]
    s.check("it is user-confirmed and source-backed",
            v["status"] == "user_confirmed" and v["source_backed"] is True and v["confirmed_by"])
    s.check("the source is the document, its page and its words",
            v["source"]["kind"] == "document" and v["source"]["document_uid"] == doc1.uid
            and v["source"]["page"] == 2 and "arrested on 14 March" in v["source"]["quote"], v["source"])
    s.check("the date was understood as a date", v["parsed"] is True and v["normalised"] == "2026-03-14")
    r = A.post(f"{base}/context/arrest_date/values", json={"value": "14.03.2026",
                                                         "source": {"label": "client, by phone"}})
    f = body(r)
    s.check("the same date written another way, from another source, is agreement, not a conflict",
            st(r) == 201 and f["outcome"] == "corroborates" and f["state"] == "known" and f["conflict"] is None
            and f["agreement"] == [{"value": "14 March 2026", "sources": 2}], f)
    r = A.post(f"{base}/context/arrest_date/values", json={"value": "14/3/26", "source": {"label": "client, by phone"}})
    s.check("the same source saying the same thing twice is not recorded twice",
            st(r) == 409 and code(r) == "duplicate", body(r))
    r = A.put(f"{base}/context/incident_date", json={"value": "some time in mid March"})
    s.check("a date that cannot be read is kept as written, and says so",
            st(r) == 200 and body(r)["value"]["parsed"] is False and body(r)["value"]["normalised"] is None, body(r))
    s.check("an unknown field is refused", st(A.put(f"{base}/context/shoe_size", json={"value": "9"})) == 422)
    s.check("an empty value is refused", st(A.put(f"{base}/context/arrest_date", json={"value": "   "})) == 422)
    r = A.put(f"{base}/context/arrest_date", json={"value": "14 March 2026", "source": {"document_uid": doc_other.uid}})
    s.check("another matter's document cannot be named as the source",
            st(r) == 422 and "not in this matter" in body(r)["detail"]["message"], body(r))

    # ------------------------------------------------------------ conflicts
    s.section("when sources disagree, nothing is chosen for the lawyer")
    r = A.post(f"{base}/context/arrest_date/values", json={"value": "16 March 2026", "source": {
        "document_uid": doc2.uid, "page": 3, "quote": "The arrest was effected on 16 March 2026."}})
    f = body(r)
    s.check("a differing value is recorded beside the others", st(r) == 201 and f["outcome"] == "conflicts", f)
    s.check("the field is conflicting, and gives no value",
            f["state"] == "conflicting" and f["value"] is None and f["conflict"] == {"open": True, "values": 2}, f)
    s.check("every source is still there to compare", len(f["values"]) == 3
            and {x["value"] for x in f["values"]} == {"14 March 2026", "14.03.2026", "16 March 2026"})
    view = A.get(f"{base}/context").json()
    s.check("the matter says which fields are conflicting",
            view["conflicting"] == ["arrest_date"] and view["counts"]["conflicting"] == 1, view["counts"])
    s.check("dismissing a conflict needs the explanation",
            st(A.post(f"{base}/context/arrest_date/resolve", json={"action": "dismiss"})) == 422)
    r = A.post(f"{base}/context/arrest_date/resolve", json={
        "action": "keep_all", "explanation": "The FIR records detention; the order records formal arrest."})
    f = body(r)
    s.check("both can be kept, with the reason", st(r) == 200 and f["state"] == "known"
            and f["conflict"]["open"] is False and f["conflict"]["resolution"] == "kept_all"
            and "formal arrest" in f["conflict"]["explanation"] and f["conflict"]["resolved_by"], f)
    s.check("the value a lawyer confirmed then speaks for the field", f["value"]["value"] == "14 March 2026")
    r = A.post(f"{base}/context/arrest_date/values", json={"value": "15 March 2026", "source": {"label": "user note"}})
    s.check("a third differing value reopens it: the settlement was about the two",
            body(r)["state"] == "conflicting" and body(r)["conflict"] == {"open": True, "values": 3}, body(r))
    sixteenth = next(x for x in body(r)["values"] if x["value"] == "16 March 2026")
    s.check("choosing needs a value", st(A.post(f"{base}/context/arrest_date/resolve", json={"action": "choose"})) == 422)
    r = A.post(f"{base}/context/arrest_date/resolve", json={"action": "choose", "fact_uid": sixteenth["fact_uid"]})
    f = body(r)
    s.check("choosing one makes it the value, confirmed",
            st(r) == 200 and f["state"] == "known" and f["value"]["value"] == "16 March 2026"
            and f["value"]["status"] == "user_confirmed" and len(f["values"]) == 1, f)
    s.check("and it keeps its own source", f["value"]["source"]["document_uid"] == doc2.uid)
    h = A.get(f"{base}/context/arrest_date/history").json()
    s.check("the others are outdated, not gone", len(h["values"]) == 4
            and sorted(x["standing"] for x in h["values"]) == ["current", "outdated", "outdated", "outdated"], h)
    s.check("and the history says how each conflict was settled",
            [x["resolution"] for x in h["resolutions"]] == ["chose", "kept_all"], h["resolutions"])
    s.check("a field with no conflict has none to settle",
            st(A.post(f"{base}/context/arrest_date/resolve", json={"action": "keep_all"})) == 409)

    # ------------------------------------------------------------ corrections
    s.section("a correction is a new value, never an edit")
    r = A.put(f"{base}/context/custody_status", json={"value": "In judicial custody"})
    first = body(r)["value"]["fact_uid"]
    r = A.put(f"{base}/context/custody_status", json={"value": "Released on interim bail",
                                                      "explanation": "Order of 20 March."})
    f = body(r)
    s.check("the new value stands", f["value"]["value"] == "Released on interim bail" and f["history"] == 1, f)
    h = A.get(f"{base}/context/custody_status/history").json()
    old = next(x for x in h["values"] if x["fact_uid"] == first)
    s.check("the old one is kept, outdated, word for word",
            old["standing"] == "outdated" and old["value"] == "In judicial custody")
    r = A.put(f"{base}/context/custody_status", json={"value": "released on interim bail."})
    s.check("stating what is already recorded writes nothing new",
            body(r)["value"]["fact_uid"] == f["value"]["fact_uid"] and body(r)["history"] == 1, body(r))

    s.section("fields that hold several values")
    A.put(f"{base}/context/provisions", json={"value": "Section 302 IPC"})
    r = A.put(f"{base}/context/provisions", json={"value": "Section 34 IPC"})
    f = body(r)
    s.check("two sections are two values, not a conflict",
            f["state"] == "known" and f["conflict"] is None and [x["value"] for x in f["value"]]
            == ["Section 34 IPC", "Section 302 IPC"], f)
    drop = next(x for x in f["values"] if x["value"] == "Section 34 IPC")
    r = A.post(f"{base}/facts/{drop['fact_uid']}/reject", json={"explanation": "Not charged."})
    s.check("one can be removed without touching the other",
            st(r) == 200 and [x["value"] for x in body(r)["value"]] == ["Section 302 IPC"], body(r))

    s.section("a field the registry does not have")
    r = A.post(f"{base}/context", json={"label": "Bail bond amount", "value": "1,25,000", "value_type": "number"})
    f = body(r)
    s.check("a lawyer adds their own, and it is typed",
            st(r) == 201 and f["key"] == "custom:bail_bond_amount" and f["group"] == "custom"
            and f["value"]["normalised"] == "125000", f)
    view = A.get(f"{base}/context").json()
    s.check("it is shown with the rest, in its own group",
            view["groups"][-1]["group"] == "custom" and field(view, "custom:bail_bond_amount") is not None)

    # ------------------------------------------------------------ the matter row
    s.section("the matter's own details move both ways")
    r = A.put(f"{base}/context/court", json={"value": "Supreme Court of India"})
    s.check("setting the court here changes the matter", st(r) == 200
            and A.get(f"/workspaces/{M}").json()["court_name"] == "Supreme Court of India")
    r = A.patch(f"/workspaces/{M}", json={"court_name": "High Court of Delhi"})
    f = A.get(f"{base}/context/court").json()
    s.check("changing it on the matter changes it here", st(r) == 200 and f["value"]["value"] == "High Court of Delhi"
            and f["value"]["source"]["label"] == "Entered on the matter", f)
    s.check("with the earlier courts in its history", f["history"] == 2, f["history"])
    r = A.post(f"{base}/facts/{f['value']['fact_uid']}/reject")
    s.check("the value the matter itself carries cannot be removed, only changed",
            st(r) == 409 and code(r) == "on_matter_record", body(r))

    # ------------------------------------------------------------ permissions
    s.section("who may read and who may change")
    s.check("no session: 401", st(anon.get(f"{base}/context")) == 401)
    s.check("a colleague not on the matter: not found", st(P.get(f"{base}/context")) == 404)
    s.check("another firm: not found", st(E.get(f"{base}/context")) == 404)
    s.check("an intern on the matter may read it", st(C.get(f"{base}/context")) == 200
            and C.get(f"{base}/context").json()["may_edit"] is False)
    r = C.put(f"{base}/context/case_stage", json={"value": "Arguments"})
    s.check("and may not change it: 403, since they can see it", st(r) == 403, body(r))
    s.check("a junior lawyer on the matter may", st(B.put(f"{base}/context/case_stage", json={"value": "Arguments"})) == 200)
    s.check("the other matter has none of this",
            field(A.get(f"/casespace/{m2.uid}/context").json(), "arrest_date") is None)

    s.section("a value reaches only those who may read its source")
    r = A.put(f"{base}/context/relief_sought", json={"value": "Regular bail", "source": {"document_uid": doc_priv.uid}})
    s.check("the owner records a value from a privileged document", st(r) == 200)
    s.check("the owner sees it", field(A.get(f"{base}/context").json(), "relief_sought") is not None)
    bobs = B.get(f"{base}/context").json()
    s.check("a junior lawyer, who may not read that document, does not",
            field(bobs, "relief_sought") is None and "relief_sought" in bobs["unknown"])
    s.check("nor in its history", B.get(f"{base}/context/relief_sought/history").json()["values"] == [])
    r = B.put(f"{base}/context/relief_sought", json={"value": "x", "source": {"document_uid": doc_priv.uid}})
    s.check("and cannot name that document as a source", st(r) == 422, body(r))

    # ------------------------------------------------------------ the engine
    s.section("the update engine: record, propose or skip")
    who = fx.principal(alice, firm_a)

    def learn(*cands: Candidate):
        with acting_as(who):
            return engine.submit(res.matter(M), list(cands), actor=who)

    def from_doc(doc, key, value, **kw):
        return Candidate(field_key=key, value=value, status="extracted", origin="document", method="model",
                         document_id=doc.id, page_number=1, quote=f"… {value} …", model_name="stand-in", **kw)

    out = learn(from_doc(doc1, "fir_number", "FIR 118/2026"), from_doc(doc1, "police_station", "Saket"))
    s.check("something new, read from the matter's papers, is recorded at once",
            [r_["relation"] for r_ in out["recorded"]] == ["new", "new"] and not out["proposed"], out)
    f = A.get(f"{base}/context/fir_number").json()
    s.check("labelled as extracted, by a model, with its page and passage",
            f["value"]["status_label"] == "Extracted" and f["value"]["method"] == "model"
            and f["value"]["source"]["page"] == 1 and f["value"]["source_backed"] is True, f["value"])
    s.check("and counted as unconfirmed", A.get(f"{base}/context").json()["counts"]["unconfirmed"] == 2)
    s.check("it says which parts of the matter it touches", "drafting" in out["affects"], out["affects"])
    out = learn(from_doc(doc1, "fir_number", "fir 118/2026"))
    s.check("the same document saying it again is skipped",
            out["skipped"] == [{"field_key": "fir_number", "reason": "already_recorded"}], out)
    out = learn(from_doc(doc2, "fir_number", "FIR 118/2026"))
    s.check("another document saying it is corroboration", out["recorded"][0]["relation"] == "corroborates", out)
    out = learn(from_doc(doc2, "police_station", "Malviya Nagar"))
    f = A.get(f"{base}/context/police_station").json()
    s.check("two documents that disagree are both recorded, and the field is conflicting",
            out["conflicting"] == ["police_station"] and f["state"] == "conflicting" and f["value"] is None, f)

    out = learn(from_doc(doc1, "arrest_date", "14 March 2026"))
    s.check("re-reading a document whose value the lawyer already set aside raises nothing",
            out["skipped"] == [{"field_key": "arrest_date", "reason": "settled_before"}] and not out["proposed"], out)
    out = learn(from_doc(doc1, "custody_status", "In police custody"))
    s.check("a reading that contradicts what a lawyer stated is proposed, not recorded",
            out["proposed"] and out["proposed"][0]["relation"] == "conflicts" and not out["recorded"], out)
    f = A.get(f"{base}/context/custody_status").json()
    s.check("the lawyer's value still stands, untouched",
            f["state"] == "known" and f["value"]["value"] == "Released on interim bail" and len(f["values"]) == 1, f)
    out2 = learn(from_doc(doc1, "custody_status", "in police custody"))
    s.check("and the same reading is not proposed twice", out2["skipped"][0]["reason"] == "already_proposed", out2)
    out3 = learn(Candidate(field_key="custody_since", value="18 March 2026", status="user_provided", origin="draft",
                           method="user", source_type="artifact", source_uid="draft-1",
                           source_label="Said while drafting the bail application"))
    s.check("something said while drafting is proposed, even though nothing contradicts it",
            out3["proposed"] and out3["proposed"][0]["relation"] == "new" and not out3["recorded"], out3)
    s.check("and is not part of the matter yet", field(A.get(f"{base}/context").json(), "custody_since") is None)
    priv = learn(from_doc(doc_priv, "case_type", "Criminal appeal", ), Candidate(
        field_key="opposing_counsel", value="Mr X", status="extracted", origin="hearing", method="model",
        source_type="hearing", source_uid="h-1", source_label="Hearing of 7 October",
        document_id=doc_priv.id, page_number=1))

    s.section("the review queue")
    q = A.get(f"{base}/proposals").json()
    s.check("the owner sees what is waiting, counted by kind",
            q["total"] == 3 and q["pending"] == {"total": 3, "by_kind": {"fact": 3}}, q["pending"])
    custody = next(x for x in q["results"] if x["payload"]["field_key"] == "custody_status")
    s.check("each says what it is, where it came from and what it would touch",
            custody["kind_label"] == "A value for a field" and custody["source"]["document_uid"] == doc1.uid
            and custody["source"]["page"] == 1 and "drafting" in custody["affects"]
            and "differs from what is recorded" in custody["title"], custody)
    s.check("a junior lawyer does not see the one read from a document they may not read",
            B.get(f"{base}/proposals").json()["pending"]["total"] == 2)
    said = next(x for x in q["results"] if x["payload"]["field_key"] == "custody_since")
    interns = C.get(f"{base}/proposals").json()
    s.check("an intern, who may not read the matter's documents, sees only what was not read from one",
            [x["proposal_uid"] for x in interns["results"]] == [said["proposal_uid"]], interns["pending"])
    s.check("and may not decide it: 403, since they can see it",
            st(C.post(f"{base}/proposals/{said['proposal_uid']}/accept")) == 403)
    s.check("one read from a document they cannot read is, to them, not there",
            st(C.post(f"{base}/proposals/{custody['proposal_uid']}/accept")) == 404)
    s.check("someone not on the matter: not found", st(P.get(f"{base}/proposals")) == 404)
    r = A.post(f"{base}/proposals/{custody['proposal_uid']}/reject", json={"note": "Superseded by the bail order."})
    s.check("rejecting it changes nothing in the matter",
            st(r) == 200 and body(r)["status"] == "rejected"
            and A.get(f"{base}/context/custody_status").json()["value"]["value"] == "Released on interim bail")
    h = A.get(f"{base}/context/custody_status/history").json()
    s.check("the refused reading is kept in the field's history, as rejected",
            any(x["standing"] == "rejected" and x["value"] == "In police custody" for x in h["values"]))
    out = learn(from_doc(doc2, "custody_status", "In police custody"))
    s.check("and is not offered again, even from another document",
            out["skipped"] == [{"field_key": "custody_status", "reason": "rejected_before"}], out)
    since = next(x for x in A.get(f"{base}/proposals").json()["results"] if x["payload"]["field_key"] == "custody_since")
    r = A.post(f"{base}/proposals/{since['proposal_uid']}/accept", json={"edits": {"relation": "x"}})
    s.check("only what a kind allows can be corrected before accepting", st(r) == 422, body(r))
    r = A.post(f"{base}/proposals/{since['proposal_uid']}/accept", json={"edits": {"value": "19 March 2026"}})
    done = body(r)
    s.check("a lawyer corrects it and accepts", st(r) == 200 and done["status"] == "accepted" and done["edited"] is True
            and done["payload"]["proposed"] == {"value": "18 March 2026"} and done["decided_by"], done)
    f = A.get(f"{base}/context/custody_since").json()
    s.check("the corrected value is now part of the matter, confirmed, with where it was said",
            f["value"]["value"] == "19 March 2026" and f["value"]["status"] == "user_confirmed"
            and f["value"]["source"]["label"] == "Said while drafting the bail application", f["value"])
    s.check("a decided proposal cannot be decided again",
            st(A.post(f"{base}/proposals/{since['proposal_uid']}/accept")) == 409
            and code(A.post(f"{base}/proposals/{since['proposal_uid']}/reject")) == "already_decided")
    r = A.post(f"{base}/proposals/batch/{priv['batch_uid']}", json={"decision": "accept"})
    s.check("everything from one input can be decided together", st(r) == 200 and len(body(r)["decided"]) == 1
            and A.get(f"{base}/proposals").json()["pending"]["total"] == 0, body(r))
    s.check("decided proposals stay readable",
            A.get(f"{base}/proposals", params={"status": "all"}).json()["total"] == 3)

    s.section("confirming what was read")
    fir = A.get(f"{base}/context/fir_number").json()
    extracted = next(x for x in fir["values"] if x["status"] == "extracted"
                     and x["source"]["document_uid"] == doc1.uid)
    r = B.post(f"{base}/facts/{extracted['fact_uid']}/confirm")
    f = body(r)
    s.check("a lawyer checks an extracted value against its source and confirms it",
            st(r) == 200 and f["value"]["status"] == "user_confirmed" and f["value"]["confirmed_by"]
            and f["value"]["method"] == "model", f["value"])
    s.check("confirming one value does not settle a conflict on another field",
            A.get(f"{base}/context/police_station").json()["state"] == "conflicting")
    s.check("a value from another matter cannot be confirmed here",
            st(A.post(f"/casespace/{m2.uid}/facts/{extracted['fact_uid']}/confirm")) == 404)

    # ------------------------------------------------------------ packs
    s.section("what a task is given")
    with acting_as(who):
        scope = cs_scope.open_scope(M, "draft")
        known, conflicting = facts.for_task(scope)
        pack = cs_context.assemble(scope, facts=known)
        text = pack.render()
        governance.clear_matter_marker()
    s.check("a draft is given the settled facts, each with its status and source",
            any(k["field_key"] == "arrest_date" and k["status"] == "User-confirmed" and "page 3" in (k["source"] or "")
                for k in known), [k for k in known if k["field_key"] == "arrest_date"])
    s.check("and is told which fields are in conflict, rather than being handed one side",
            conflicting == ["police_station"] and not any(k["field_key"] == "police_station" for k in known))
    s.check("in the prompt they are labelled facts inside the fence",
            "RECORDED FACTS" in text and "[F1]" in text and text.index("<<<MATTER MATERIAL") < text.index("RECORDED FACTS"))
    with acting_as(fx.principal(bob, firm_a)):
        bob_known, _ = facts.for_task(cs_scope.open_scope(M, "draft"))
    s.check("someone who may not read a source is not given what was read from it",
            not any(k["field_key"] in ("relief_sought", "case_type") for k in bob_known)
            and any(k["field_key"] == "relief_sought" for k in known))

    # ------------------------------------------------------------ history
    s.section("Case History")
    P.get(f"{base}/context")                      # a refusal, which must not appear
    hist = A.get(f"{base}/history", params={"limit": 100}).json()
    summaries = [x["summary"] for x in hist["results"]]
    s.check("it starts where the matter did", summaries[-1] == "CaseSpace created", summaries[-3:])
    s.check("and says what changed, newest first",
            "Arrest date: conflict settled" in summaries and "Custody status set" in summaries
            and "A proposal accepted after correction" in summaries and "A proposal rejected" in summaries
            and "FIR number confirmed" in summaries and "Matter details updated" in summaries, summaries)
    s.check("with who and when", all(x["at"] for x in hist["results"])
            and {x["actor"] for x in hist["results"]} >= {alice.name, bob.name})
    s.check("a refusal is not part of a matter's history", not any("denied" in x.lower() or "refus" in x.lower()
                                                                  for x in summaries))
    raw = fetch_all("SELECT metadata, previous_state, new_state FROM audit_events WHERE organization_id = %s "
                    "AND matter_id = %s AND event_type IN ('MATTER_CONTEXT_CHANGED', 'MATTER_PROPOSAL_DECIDED')",
                    [firm_a.id, m1.id])
    blob = " ".join(str(r_) for r_ in raw)
    s.check("the audit stream names fields and rows, never a value",
            raw and "March" not in blob and "custody" not in blob.replace("custody_status", "").replace(
                "custody_since", "").lower().replace("custody status", "").replace("in custody since", ""), blob[:300])
    page = A.get(f"{base}/history", params={"limit": 5}).json()
    nxt = A.get(f"{base}/history", params={"limit": 5, "before": page["next_before"]}).json()
    s.check("it pages without repeating",
            len(page["results"]) == 5 and page["has_more"] is True
            and not {x["cursor"] for x in page["results"]} & {x["cursor"] for x in nxt["results"]})
    only = A.get(f"{base}/history", params={"kind": "review", "limit": 100}).json()
    s.check("and can be narrowed to one kind", {x["kind"] for x in only["results"]} == {"review"}, only["results"][:2])
    s.check("an intern on the matter may read it; someone outside may not",
            st(C.get(f"{base}/history")) == 200 and st(P.get(f"{base}/history")) == 404)
    chain = __import__("Backend.orchestration.audit", fromlist=["verify_chain"]).verify_chain(firm_a.id)
    s.check("the firm's audit chain still verifies", chain.get("ok") is True, chain)

    # ------------------------------------------------------------ export
    s.section("an export of the workspace carries what is recorded")
    from Backend.exports import builder

    with acting_as(who):
        document, counts = builder.build(who, scope="context")
    mine = next((m for m in document["matter_context"] if m["matter_uid"] == M), None)
    arrest = next((f_ for f_ in (mine or {}).get("fields", []) if f_["field"] == "arrest_date"), None)
    s.check("the matter's context is in the export, with each value's status and source",
            arrest and arrest["values"][0]["value"] == "16 March 2026" and arrest["values"][0]["status"] == "user_confirmed"
            and arrest["values"][0]["source_document_uid"] == doc2.uid and arrest["values"][0]["page"] == 3
            and counts["context_fields"] >= 5, arrest)
    s.check("without the quoted passages, which are text of the documents",
            "arrest was effected" not in str(document["matter_context"]) and "quote" not in str(document["matter_context"]))

    # ------------------------------------------------------------ processing, over HTTP
    s.section("the processing setting, over HTTP")
    r = A.get(f"{base}/processing")
    s.check("a lawyer reads where the matter's content may go",
            st(r) == 200 and body(r)["mode"] == "policy" and body(r)["external"]["permitted"] is False
            and body(r)["external"]["reasons"] and body(r)["always_local"] == ["extract", "index"], body(r))
    s.check("someone outside the matter: not found", st(P.get(f"{base}/processing")) == 404
            and st(E.get(f"{base}/processing")) == 404 and st(anon.get(f"{base}/processing")) == 401)
    s.check("a junior lawyer may read it and may not change it",
            B.get(f"{base}/processing").json()["may_change"] is False
            and st(B.put(f"{base}/processing", json={"mode": "local_only"})) == 403)
    r = A.put(f"{base}/processing", json={"mode": "local_only"})
    s.check("the owner marks it local-only", st(r) == 200 and body(r)["mode"] == "local_only"
            and "this matter is marked for processing on this deployment only" in body(r)["external"]["reasons"])
    s.check("an unknown mode is a 422", st(A.put(f"{base}/processing", json={"mode": "anywhere"})) == 422)
    s.check("the key cannot be written through the matter's own route",
            code(A.patch(f"/workspaces/{M}", json={"metadata": {"processing": "policy"}})) == "reserved_key")
    s.check("the change shows in Case History",
            "Processing setting changed" in [x["summary"] for x in A.get(f"{base}/history").json()["results"]])

    # ------------------------------------------------------------ deletion
    s.section("when a document is deleted")
    learn(from_doc(doc1, "district", "South Delhi"))
    pending = learn(from_doc(doc1, "court", "Sessions Court, Saket"))
    s.check("(a reading against the matter's own court is proposed)", len(pending["proposed"]) == 1, pending)
    out = cs_retention.purge_document(doc1.id)
    s.check("its unconfirmed values are withdrawn, and its undecided proposals removed",
            out["values_withdrawn"] >= 2 and out["proposals_removed"] == 1, out)
    view = A.get(f"{base}/context").json()
    s.check("a value only that document stood behind is no longer part of the matter",
            field(view, "district") is None and "district" in view["unknown"])
    h = A.get(f"{base}/context/district/history").json()
    s.check("its history keeps that it was read, without the passage",
            h["values"][0]["standing"] == "source_removed" and h["values"][0]["source"] == {
                "kind": "removed", "label": "The document this was read from has been deleted."}, h["values"][0])
    fir = A.get(f"{base}/context/fir_number").json()
    kept = next(x for x in fir["values"] if x["status"] == "user_confirmed")
    s.check("a value a lawyer confirmed stays, marked as having lost its source",
            kept["standing"] == "current" and kept["source"]["kind"] == "removed" and kept["source_backed"] is False
            and "quote" not in kept["source"], kept)
    s.check("no passage of the deleted document is left anywhere in the matter's context",
            not fetch_one("SELECT 1 AS x FROM matter_facts WHERE matter_id = %s AND (document_id = %s "
                          "OR quote LIKE %s OR quote LIKE %s)", [m1.id, doc1.id, "%South Delhi%", "%Saket%"])
            and not fetch_one("SELECT 1 AS x FROM matter_proposals WHERE matter_id = %s AND document_id = %s",
                              [m1.id, doc1.id]))

    s.section("when the matter is deleted")
    r = A.delete(f"/workspaces/{M}")
    s.check("the matter is scheduled for deletion", st(r) == 200 and body(r)["scheduled"] is True, body(r))
    r = A.put(f"{base}/context/case_stage", json={"value": "Disposed"})
    s.check("its context cannot be changed while it waits", st(r) in (403, 404, 409), (st(r), body(r)))
    out = cs_retention.purge_matter(m1.id)
    s.check("purging it removes everything recorded about it",
            out["matter_facts"] > 0 and not fetch_one("SELECT 1 AS x FROM matter_facts WHERE matter_id = %s", [m1.id])
            and not fetch_one("SELECT 1 AS x FROM matter_proposals WHERE matter_id = %s", [m1.id])
            and not fetch_one("SELECT 1 AS x FROM matter_fact_resolutions WHERE matter_id = %s", [m1.id]), out)

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    governance.clear_matter_marker()
    s.finish(fx)
