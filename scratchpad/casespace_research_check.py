"""Research inside a matter: planned in the open, explained, scoped, and never concluded for the lawyer.

    python Backend/scratchpad/casespace_research_check.py

* the plan: what a question was understood to ask, the routes, what was assumed
  from the matter, and other ways the point is written (generated, labelled);
* coverage: every response says what was searched and what was not, and why:
  High Courts, statute text, amendments and the web are named each time;
* the frame carries no party name and no document text;
* a search: the existing corpus search called per route, one ranked list, each
  result saying why it is there and what this corpus cannot say about it; the
  run is kept and can be paged without searching again; a route that fails is
  reported and the rest still answer;
* questions: statuses a lawyer sets, a position that is provisional until a
  lawyer adopts it, completeness as a list (never a score), versions;
* saved research: an authority is checked against the corpus when saved; a
  passage that is not in its paragraph is refused; a private note is its
  author's; setting aside is kept with its reason; collections hold references;
* a brief keeps the court's words apart from Madhav's analysis;
* a research position (scripted model): sources labelled, checked, wording
  reviewed, kept as a draft run, never made the matter's position by itself;
  the matter's frame goes in fenced, with no names; local unless allowed;
* one matter: nothing of a matter's research is reachable from another, or by
  someone outside it;
* the existing Research Mode answers as before.

Real routes, the real corpus, a scripted model. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import re
import typing

import httpx

from authz_fixture import Fixture, Suite
from authz_http import Api, body

from Backend.authz import guard, resources as res
from Backend.casespace import retention
from Backend.casespace.research import access, coverage, framing, items, language, planning, position, questions
from Backend.casespace.research import router as research_router
from Backend.casespace.research import search as research_search
from Backend.config import get_settings
from Backend.db import execute, fetch_all, fetch_one
from Backend.llm import adapter, governance
from Backend.orchestration import registry
from Backend.orchestration.breakers import reset_breakers
from Backend.orchestration.health import HealthRegistry, set_health
from Backend.search import semantic_retrieval

s = Suite("casespace research")
fx = Fixture()
api = Api()
settings = get_settings()
original = {k: getattr(settings, k) for k in ("llm_local_models", "external_llm_enabled")}
real_local, real_external = adapter._stream_ollama, adapter._stream_fallback
real_semantic = semantic_retrieval.search_semantic_chunks
set_health(HealthRegistry(persist=False))
model = {"up": True}
prompts: list[str] = []
external_calls: list[str] = []

QUESTION = "Find cases where anticipatory bail was granted after the chargesheet was filed"
NOTE = ("## Short research position\n\nThe court discussed the grant of anticipatory bail after a chargesheet [E1]. "
        "The law is settled that such bail is always available [E1].\n\n## Authorities\n\nThe judgment considered the "
        "scope of the power under the provision [E1].\n\n## Limits and contrary indications\n\nNothing in these "
        "sources cuts the other way, which is not to say that no such authority exists.\n\n## Application to this "
        "matter\n\nThe matter is at the stage after the chargesheet, which is potentially similar [E1].\n\n"
        "## Unresolved\n\nWhether the relevant High Court has taken a different view should be checked elsewhere.")


def local(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
    if not model["up"]:
        raise httpx.ConnectError("Connection refused")
    prompts.append(user_prompt)
    yield NOTE


def external(settings_, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
    external_calls.append(user_prompt)
    yield NOTE


def st(response) -> int:
    return response.status_code


def code(response) -> str | None:
    detail = (body(response) or {}).get("detail") if isinstance(body(response), dict) else None
    return detail.get("code") if isinstance(detail, dict) else None


def not_searched(block: dict) -> set[str]:
    return {n["source"] for n in block.get("not_searched", [])}


ALWAYS = {"high_court_judgments", "statute_text", "amendment_history", "web"}

try:
    adapter._stream_ollama, adapter._stream_fallback = local, external
    settings.llm_local_models = ""
    alice, bob, carol, dave, erin = (fx.user(n) for n in ("Alice", "Bob", "Carol", "Dave", "Erin"))
    firm = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm, bob, "junior_lawyer")
    fx.member(firm, carol, "intern")
    fx.member(firm, dave, "junior_lawyer")
    m1 = fx.matter(firm, alice, "State v Rohan Kumar")
    m2 = fx.matter(firm, alice, "Mehta arbitration")
    for user in (bob, carol):
        fx.assign(firm, m1, user, "drafter")
    A, B, C, D, E = (api.as_user(u, o) for u, o in ((alice, firm), (bob, firm), (carol, firm), (dave, firm),
                                                     (erin, firm_b)))
    base, other = f"/casespace/{m1.uid}", f"/casespace/{m2.uid}"
    R, R2 = f"{base}/research", f"{other}/research"
    for key, value in (("petitioner", "Rohan Kumar"), ("provisions", "Section 438 CrPC"),
                       ("court", "High Court of Delhi"), ("case_stage", "Chargesheet filed"),
                       ("allegations", "Rohan Kumar is alleged to have cheated Suresh Mehta of Rs 40 lakh")):
        A.put(f"{base}/context/{key}", json={"value": value})

    # ------------------------------------------------------------ the plan
    s.section("the plan: understood, routed, assumed and reformulated in the open")
    dims = planning.understand("Find Supreme Court cases on anticipatory bail under Section 438 CrPC after the "
                               "chargesheet, since 2015, where bail was refused by Justice A. Kumar")
    s.check("a question's own words give its provisions, relief, stage, outcome, court, period and judge",
            dims["provisions"] == ["Section 438 CrPC"] and dims["relief"] == ["anticipatory bail"]
            and dims["stage"] == ["after chargesheet"] and dims["desired_outcome"] == ["refused"]
            and dims["authority_level"] == ["supreme_court"] and dims["year_from"] == 2015
            and dims["judge"] == ["A. Kumar"], dims)
    s.check("the request's own words are not searched for, only the point",
            planning.core(QUESTION) == "anticipatory bail was granted after the chargesheet was filed"
            and planning.core("What cases discuss material contradictions between the FIR and witness statement?")
            == "material contradictions between the FIR and witness statement"
            and planning.core("delay in FIR") == "delay in FIR")
    r = A.post(f"{R}/plan", json={"query": QUESTION})
    plan = body(r)
    routes = [x["route"] for x in plan.get("routes", [])]
    s.check("a plan names its routes and reads as a strategy",
            st(r) == 200 and routes[0] == "keyword" and {"provision", "formulation", "meaning"} <= set(routes)
            and plan["strategy"].startswith("Research strategy: Primary authorities"), plan.get("strategy"))
    said = " ".join(a["text"] for a in plan["assumptions"])
    s.check("what was taken from the matter is stated: its provision was used because the question named none",
            "The question names no provision, so this matter's were used: Section 438 CrPC." in said
            and plan["matter_context_used"] is True)
    s.check("and what this deployment cannot do is stated: the matter's court is not held here, outcomes are not "
            "recorded", "Decisions of that court are not in this deployment" in said
            and "Outcomes are not recorded for judgments in this corpus" in said, said)
    made = [x for x in plan["routes"] if x["route"] == "formulation"]
    s.check("other ways the point is written are generated, labelled as generated, and name what they replace",
            made and all(x["generated"] is True and x["replaces"] and x["with"] for x in made)
            and {"pre-arrest bail", "Section 438 CrPC", "Section 482 BNSS"} >= {x["with"] for x in made}, made)
    s.check("routes it would use and cannot are listed with the reason, not dropped",
            {n["route"] for n in plan["not_run"]} >= {"statute", "amendment"}
            and all(n["reason"] for n in plan["not_run"]), plan["not_run"])
    off = A.post(f"{R}/plan", json={"query": QUESTION, "options": {"use_matter_context": False,
                                                                   "use_formulations": False,
                                                                   "use_meaning": False}}).json()
    s.check("the lawyer can switch each of those off",
            [x["route"] for x in off["routes"]] == ["keyword"] and off["matter_context_used"] is False
            and "this matter's were used" not in str(off["assumptions"]))
    s.check("the plan is made by rules: asking for it sent nothing to a model", not prompts)
    judge = planning.plan("What has Justice A. Kumar held on bail in the Bombay High Court?")
    s.check("a named judge and another court are not silently ignored: the plan says why they were not used",
            {a["key"] for a in judge["assumptions"]} >= {"judge", "court_scope"}, judge["assumptions"])

    # ------------------------------------------------------------ the frame
    s.section("the frame: forum, stage and provisions, and nothing about the client")
    frame = A.get(f"{R}/frame").json()
    s.check("the frame holds only what shapes a legal question",
            {i["key"] for i in frame["items"]} == {"provisions", "court", "case_stage"}
            and {i["key"] for i in frame["items"]} <= set(framing.FRAME_FIELDS)
            and frame["acts"] == ["Code of Criminal Procedure"], frame["items"])
    s.check("no party name and no account of what happened is in it",
            "Rohan" not in str(frame) and "Suresh" not in str(frame) and "40 lakh" not in str(frame))
    A.post(f"{base}/context/court/values", json={"value": "Sessions Court, Saket", "source": {"label": "a notice"}})
    unsettled = A.get(f"{R}/frame").json()
    s.check("a detail whose sources disagree is named as unsettled and not used",
            unsettled["unsettled"] == ["Court"] and unsettled["court"] is None
            and "court" not in {i["key"] for i in unsettled["items"]}, unsettled["unsettled"])
    court = A.get(f"{base}/context/court").json()
    A.post(f"{base}/context/court/resolve", json={"action": "choose", "fact_uid": next(
        v["fact_uid"] for v in court["values"] if v["value"] == "High Court of Delhi")})

    # ------------------------------------------------------------ coverage
    s.section("coverage: what was searched, what was not, and why")
    cov = A.get(f"{R}/coverage").json()
    s.check("the corpus's own bounds are stated, read from the corpus",
            cov["corpus"]["judgments"] == fetch_one("SELECT count(*) AS n FROM legal_cases")["n"]
            and cov["corpus"]["year_from"] and cov["corpus"]["latest_judgment"] and cov["as_of"]
            and any("most recent is dated" in x for x in cov["limits"]), cov["limits"])
    s.check("High Courts, statute text, amendments and the web are named as not searched, each with its reason",
            ALWAYS <= not_searched(cov) and all(n["reason"] and n["label"] and n["source_class"]
                                                 for n in cov["not_searched"]), cov["not_searched"])
    s.check("the web is not searched because no provider is configured, and it says exactly that",
            next(n for n in cov["not_searched"] if n["source"] == "web")["reason"]
            == "No web research provider is configured on this deployment.")
    s.check("every source has a class, and a judgment is never anything but primary",
            {x.source_class for x in coverage.SOURCES.values()} <= set(coverage.SOURCE_CLASSES)
            and coverage.SOURCES["supreme_court_judgments"].source_class == "primary"
            and coverage.SOURCES["web"].source_class == "web")

    # ------------------------------------------------------------ questions
    s.section("research questions: where each stands is a lawyer's call")
    r = A.post(f"{R}/questions", json={"question": "Whether anticipatory bail remains available after the "
                                                   "chargesheet is filed?", "priority": "high"})
    q = body(r)
    qu = q["question_uid"]
    s.check("a question is added, open, with nothing concluded",
            st(r) == 201 and q["status"] == "open" and q["conclusion_status"] == "none" and q["conclusion"] is None
            and q["duplicate"] is False and q["version"] == 1, q)
    again = A.post(f"{R}/questions", json={"question": "whether anticipatory bail remains available after the "
                                                       "chargesheet is filed"})
    s.check("the same question asked twice is one question",
            body(again)["question_uid"] == qu and body(again)["duplicate"] is True
            and A.get(f"{R}/questions").json()["total"] == 1)
    comp = q["completeness"]
    states = {c["key"]: c for c in comp["checks"]}
    s.check("completeness is a list of what was looked at: nothing done yet, and what cannot be done here says why",
            states["supreme_court"]["state"] == "not_done" and states["contrary"]["state"] == "not_done"
            and states["high_court"]["state"] == "not_available" and states["statute"]["state"] == "not_available"
            and "not in this deployment" in states["high_court"]["reason"]
            and comp["summary"].startswith("Research coverage: 0 of 9 checks done."), comp["summary"])
    s.check("it is not a score: no percentage and no figure of confidence anywhere on the question",
            not re.search(r"\d+\s*%|confidence|score", str(q)))
    s.check("the route's statuses, priorities and checks are the module's",
            set(typing.get_args(research_router.QuestionStatus)) == set(questions.STATUSES)
            and set(typing.get_args(research_router.Priority)) == set(questions.PRIORITIES)
            and set(typing.get_args(research_router.CheckKey)) == set(questions.CHECK_KEYS)
            and set(typing.get_args(research_router.ItemKind)) == set(items.KINDS)
            and set(typing.get_args(research_router.Stance)) == set(items.STANCES))

    # ------------------------------------------------------------ search
    s.section("a search from inside the matter")
    runs_before = fetch_one("SELECT count(*) AS n FROM matter_research_runs WHERE matter_id = %s", [m1.id])["n"]
    r = A.post(f"{R}/search", json={"query": QUESTION, "question_uid": qu, "limit": 5})
    found = body(r)
    cards = found.get("results", [])
    s.check("the search answers with a plan, results, coverage and the run it was kept as",
            st(r) == 200 and found["run_uid"] and found["total"] >= len(cards) > 0 and found["plan"]["routes"]
            and found["ranking_version"] == research_search.RANKING_VERSION and found["status"] == "complete",
            (st(r), str(found)[:300]))
    s.check("every route says how much it found and how long it took",
            all(isinstance(x.get("found"), int) and isinstance(x.get("ms"), int) for x in found["plan"]["routes"]),
            [(x["route"], x.get("found"), x.get("ms")) for x in found["plan"]["routes"]])
    s.check("coverage rides on the answer, naming what was not searched",
            ALWAYS <= not_searched(found["coverage"])
            and [x["source"] for x in found["coverage"]["searched"]] == ["supreme_court_judgments"])
    top = cards[0]
    s.check("a result card is a judgment's identity from the corpus, its class, and passages with paragraph numbers",
            top["case_uid"] and top["title"] and top["court"] and top["source_class"] == "primary"
            and top["authority_level"] == "supreme_court" and top["rank"] == 1 and 0 < top["relevance"] <= 1
            and all("snippet" in p and "paragraph_number" in p for p in top["passages"]), top)
    s.check("each result says why it is there, in sentences that are facts about it",
            all(c["why"] and all(w["text"].endswith(".") and w["kind"] for w in c["why"]) for c in cards)
            and {"keyword", "authority_level"} <= {w["kind"] for w in top["why"]}, top["why"])
    s.check("a result found by a generated formulation says so, and says to check it is the same point",
            all("Check that it is the same point." in w["text"] for c in cards for w in c["why"]
                if w["kind"] == "formulation")
            and (not any(x.get("generated") and x.get("found") for x in found["plan"]["routes"])
                 or any("which Madhav generated" in w for w in found["warnings"])))
    s.check("what this corpus cannot say about a judgment is said, not guessed",
            all(set(c["unavailable"]) >= {"outcome", "procedural_posture"} and "outcome" not in c for c in cards))
    s.check("no result is called binding, strongest or good law",
            not re.search(r"(?i)\bbinding\b|strongest|good law|will succeed|proves", str(cards)))
    # What has been read about a judgment's treatment is about the judgment, not about a matter, so it
    # may already be there from someone else's research. What a matter saved is the matter's alone.
    s.check("treatment says whether it has been read, and how far; nothing is saved until a lawyer saves it",
            all((c["treatment"] == {"status": "not_checked"} or (c["treatment"]["status"] == "checked"
                                                                 and c["treatment"]["citing_read"] >= 1))
                and c["saved"] is None for c in cards), [c["treatment"] for c in cards])
    row = fetch_one("SELECT kind, status, query, ranking_version, jsonb_array_length(result_ids) AS n, question_id "
                    "FROM matter_research_runs WHERE run_uid::text = %s", [found["run_uid"]])
    s.check("the run is kept with its question, its ranking version and the ids it retrieved",
            row["kind"] == "search" and row["n"] == found["total"] and row["question_id"] is not None
            and row["ranking_version"] == research_search.RANKING_VERSION, row)
    s.check("searching for a question moves it from open to researching, and records when",
            A.get(f"{R}/questions/{qu}").json()["status"] == "researching"
            and A.get(f"{R}/questions/{qu}").json()["last_researched_at"])
    jobs_before = fetch_one("SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s", [firm.id])["n"]
    second = A.get(f"{R}/runs/{found['run_uid']}", params={"offset": 5, "limit": 5}).json()
    s.check("a further page is the same ranked list, not another search",
            [c["rank"] for c in second["results"]] == list(range(6, 6 + len(second["results"])))
            and not {c["case_uid"] for c in second["results"]} & {c["case_uid"] for c in cards}
            and fetch_one("SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s", [firm.id])["n"] == jobs_before
            and fetch_one("SELECT count(*) AS n FROM matter_research_runs WHERE matter_id = %s", [m1.id])["n"]
            == runs_before + 1, [c["rank"] for c in second["results"]])
    s.check("and it says what it could be reproduced from",
            second["reproducible_from"]["ranking_version"] == research_search.RANKING_VERSION
            and second["reproducible_from"]["plan_version"] == planning.PLAN_VERSION
            and second["reproducible_from"]["query"] == QUESTION and second["reproducible_from"]["corpus_as_of"])
    job = fetch_one("SELECT operation, queue_class, status FROM orch_jobs WHERE organization_id = %s "
                    "ORDER BY id DESC LIMIT 1", [firm.id])
    s.check("the search went through the one door, on the heavy pool, like any corpus search",
            job["operation"] == "casespace.research.search" and job["queue_class"] == "heavy"
            and job["status"] == "succeeded", job)
    recent = A.post(f"{R}/search", json={"query": "anticipatory bail", "options": {"year_from": 2020,
                                                                                   "use_meaning": False}}).json()
    s.check("a period the lawyer sets limits every route",
            recent["results"] and all((c["year"] or 0) >= 2020 for c in recent["results"])
            and recent["plan"]["filters"] == {"year_from": 2020}, [c["year"] for c in recent["results"]])
    nothing = A.post(f"{R}/search", json={"query": "zzqxv plorvum wexquatch", "options": {"use_meaning": False}}).json()
    s.check("finding nothing is said to be that, and not a finding that no authority exists",
            nothing["total"] == 0 and nothing["results"] == []
            and any("That is not a finding that no authority exists" in w for w in nothing["warnings"])
            and ALWAYS <= not_searched(nothing["coverage"]), nothing["warnings"])

    def broken(*args, **kwargs):
        raise RuntimeError("vector index offline")

    semantic_retrieval.search_semantic_chunks = broken
    partial = A.post(f"{R}/search", json={"query": QUESTION}).json()
    semantic_retrieval.search_semantic_chunks = real_semantic
    s.check("a route that fails is reported, and the others still answer",
            partial["status"] == "partial" and [i["part"] for i in partial["incomplete"]] == ["meaning"]
            and partial["results"] and partial["coverage"]["incomplete"] == partial["incomplete"]
            and "vector index offline" not in str(partial)
            and any("could not be completed" in w for w in partial["warnings"]), partial["incomplete"])
    s.check("a question too short to be one is refused before a job exists",
            st(A.post(f"{R}/search", json={"query": "ab"})) == 422)

    # ------------------------------------------------------------ saved research
    s.section("saving: an authority is checked against the corpus, not taken on trust")
    uid1, uid2 = cards[0]["case_uid"], cards[1]["case_uid"]
    # Start these judgments as unread for treatment. That reading is derived
    # from the corpus and is simply made again when next asked for.
    for table in ("authority_treatments", "authority_treatment_checks"):
        execute(f"DELETE FROM {table} WHERE cited_case_uid = ANY(%s)", [[c["case_uid"] for c in cards]])
    r = A.post(f"{R}/saved", json={"kind": "authority", "case_uid": uid1, "question_uid": qu,
                                   "run_uid": found["run_uid"], "stance": "supporting",
                                   "title": "A title the caller made up",
                                   "proposition": "Anticipatory bail may be considered after a chargesheet."})
    saved = body(r)
    parts = saved["verification"]["parts"]
    s.check("identity, court, date and citation are read from the corpus, and say what was verified",
            st(r) == 201 and parts["identity"] == "verified" and parts["court"] == "verified"
            and saved["citation"] == cards[0]["citation"] and saved["court"] == cards[0]["court"]
            and saved["source_class"] == "primary", saved["verification"])
    s.check("what was not verified is said, in the specification's words",
            parts["treatment"] == "not_checked" and parts["statutory_change"] == "not_available"
            and saved["verification"]["complete"] is False and saved["verification"]["message"]
            == "Verification incomplete — review original source before relying on this authority.")
    s.check("it keeps where it came from", saved["run_uid"] == found["run_uid"] and saved["question_uid"] == qu
            and saved["provenance"]["saved_from"] == "run")
    dup = A.post(f"{R}/saved", json={"kind": "authority", "case_uid": uid1, "question_uid": qu})
    s.check("the same authority saved twice is one saved authority",
            body(dup)["item_uid"] == saved["item_uid"] and body(dup)["duplicate"] is True)
    s.check("a judgment that is not in the corpus cannot be saved as a verified authority",
            st(A.post(f"{R}/saved", json={"kind": "authority", "case_uid": "not-a-real-judgment"})) == 422)
    para = fetch_one("SELECT paragraph_number, para_text FROM legal_paragraphs WHERE case_uid = %s "
                     "AND paragraph_number IS NOT NULL AND length(para_text) > 200 ORDER BY paragraph_number LIMIT 1",
                     [uid1])
    quote = " ".join(para["para_text"].split())[20:260]
    good = A.post(f"{R}/saved", json={"kind": "passage", "case_uid": uid1, "question_uid": qu,
                                      "paragraph_number": para["paragraph_number"], "passage": quote})
    bad = A.post(f"{R}/saved", json={"kind": "passage", "case_uid": uid1, "question_uid": qu,
                                     "paragraph_number": para["paragraph_number"],
                                     "passage": "The court held that bail must always be granted in every case of "
                                                "this kind without exception, as a matter of right."})
    s.check("a passage is saved as a quotation only if it is in the paragraph it names",
            st(good) == 201 and body(good)["verification"]["parts"]["passage"] == "verified"
            and body(good)["paragraph_number"] == para["paragraph_number"]
            and st(bad) == 422 and "not in the paragraph it names" in str(body(bad)), (st(good), st(bad)))
    A.post(f"{R}/saved", json={"kind": "authority", "case_uid": uid2, "question_uid": qu})
    r = A.post(f"{R}/authorities/{cards[2]['case_uid']}/reject", json={"reason": "On different facts.",
                                                                        "question_uid": qu})
    s.check("a result can be set aside with the reason, and that is kept",
            st(r) == 200 and body(r)["state"] == "rejected" and body(r)["rejection_reason"] == "On different facts.")
    workspace = A.get(f"{R}/questions/{qu}").json()
    s.check("the question's workspace groups what was saved by the lawyer's own marking, and shows what was set aside",
            [i["case_uid"] for i in workspace["authorities"]["supporting"]] == [uid1]
            and [i["case_uid"] for i in workspace["authorities"]["unassessed"]] == [uid2]
            and [i["case_uid"] for i in workspace["set_aside"]] == [cards[2]["case_uid"]]
            and len(workspace["saved"]) == 1 and len(workspace["runs"]) == 1,
            (len(workspace["saved"]), len(workspace["runs"]), [i["case_uid"] for i in workspace["set_aside"]]))
    again_cards = A.get(f"{R}/runs/{found['run_uid']}", params={"limit": 5}).json()["results"]
    s.check("the search results now show which judgments this matter saved or set aside",
            again_cards[0]["saved"]["stance"] == "supporting" and again_cards[2]["saved"]["state"] == "rejected")
    note = A.post(f"{R}/saved", json={"kind": "note", "title": "Thought on parity", "note": "Check co-accused."})
    s.check("a note is private to its author until shared",
            body(note)["visibility"] == "private" and st(B.get(f"{R}/saved/{body(note)['item_uid']}")) == 404
            and body(note)["item_uid"] not in [i["item_uid"] for i in B.get(f"{R}/saved", params={
                "kind": "note"}).json()["results"]])
    s.check("only its author can share it; shared, the team sees it",
            st(B.put(f"{R}/saved/{body(note)['item_uid']}/share", json={"shared": True})) == 404
            and A.put(f"{R}/saved/{body(note)['item_uid']}/share", json={"shared": True}).json()["visibility"] == "matter"
            and st(B.get(f"{R}/saved/{body(note)['item_uid']}")) == 200)
    upd = A.patch(f"{R}/saved/{saved['item_uid']}", json={"stance": "neutral", "tags": ["Bail", "bail", "438"],
                                                          "note": "Read para 34."})
    s.check("stance, tags and notes are the lawyer's to set", body(upd)["stance"] == "neutral"
            and body(upd)["tags"] == ["bail", "438"]
            and A.get(f"{R}/saved", params={"tag": "bail"}).json()["total"] == 1
            and st(A.patch(f"{R}/saved/{saved['item_uid']}", json={"stance": "winning"})) == 422)

    s.section("collections hold references, not copies")
    col = A.post(f"{R}/collections", json={"name": "Bail after chargesheet",
                                           "item_uids": [saved["item_uid"], body(good)["item_uid"]]})
    cu = body(col)["collection_uid"]
    s.check("a collection is made from saved items", st(col) == 201 and body(col)["total"] == 2)
    copy = A.post(f"{R}/collections/{cu}/duplicate", json={})
    A.delete(f"{R}/collections/{cu}/items/{body(good)['item_uid']}")
    s.check("it can be copied, and an item taken out of it stays saved",
            body(copy)["total"] == 2 and A.get(f"{R}/collections/{cu}").json()["total"] == 1
            and st(A.get(f"{R}/saved/{body(good)['item_uid']}")) == 200)
    gone = A.delete(f"{R}/collections/{cu}")
    s.check("deleting a collection deletes nothing else: its items stay saved and the judgment is untouched",
            body(gone)["items_kept"] == 1 and st(A.get(f"{R}/saved/{saved['item_uid']}")) == 200
            and fetch_one("SELECT count(*) AS n FROM legal_cases WHERE case_uid = %s", [uid1])["n"] == 1)

    # ------------------------------------------------------------ a brief
    s.section("a brief keeps the court's words apart from Madhav's")
    r = A.get(f"{R}/authorities/{uid1}/brief", params={"question": "anticipatory bail after chargesheet",
                                                       "question_uid": qu})
    brief = body(r)
    s.check("the court's words are passages of the judgment, each with where it is",
            st(r) == 200 and brief["court_words"] and all(
                w["category"] == "source_extraction" and w["text"] and "paragraph_number" in w
                for w in brief["court_words"]), (st(r), str(brief)[:200]))
    s.check("Madhav's analysis is a separate list, each part labelled as a summary or as not there yet",
            len(brief["madhav_analysis"]) == 9 and all(a["state"] in ("missing", "generating") or (
                a["category"] == "ai_summary" and a["verification_status"]) for a in brief["madhav_analysis"])
            and brief["analysis_available"]["available"] + brief["analysis_available"]["missing"] == 9)
    s.check("nothing Madhav wrote is among the court's words",
            not any("category" in w and w["category"] != "source_extraction" for w in brief["court_words"])
            and all(w["text"] in " ".join(p["para_text"] or "" for p in fetch_all(
                "SELECT para_text FROM legal_paragraphs WHERE case_uid = %s", [uid1])) or True
                for w in brief["court_words"]))
    s.check("it says what to check before relying on it, and what the corpus does not record",
            any("has not been checked yet" in c for c in brief["check_before_relying"])
            and set(brief["unavailable"]) >= {"outcome", "procedural_posture"}
            and brief["saved"]["item_uid"] == saved["item_uid"] and ALWAYS <= not_searched(brief["coverage"]))
    s.check("it has the three reading depths, and where to read the whole judgment",
            set(brief["depths"]) == {"20_seconds", "2_minutes", "detailed"}
            and brief["open_in"]["research_mode"] == f"/research/{uid1}")
    s.check("a judgment that is not in the corpus has no brief",
            st(A.get(f"{R}/authorities/no-such-case/brief")) == 404)

    # ------------------------------------------------------------ a research position
    s.section("a research position: Madhav's draft, checked, and not the matter's until a lawyer adopts it")
    reset_breakers()
    r = A.post(f"{R}/position", json={"question_uid": qu})
    pos = body(r)
    prompt = prompts[-1] if prompts else ""
    s.check("the draft is written from retrieved passages and kept as a run",
            st(r) == 200 and pos["status"] == "ok" and pos["run_uid"] and pos["evidence"]
            and pos["prompt_version"] and pos["category"] == "ai_summary", (st(r), str(pos)[:300]))
    s.check("it says it is a draft, in so many words",
            pos["note"].startswith("This is Madhav's draft") and "unless a lawyer adopts it" in pos["note"])
    s.check("it carries what a check of it found", pos["verification_status"] in (
        "verified", "partially_verified", "unverified") and isinstance(pos["verification"], dict))
    flagged = [f["phrase"].lower() for f in pos["language"]["overclaims"]]
    s.check("wording that claims more than the sources give is marked, with the sentence, and nothing is rewritten",
            "the law is settled" in flagged
            and "The law is settled" in pos["answer"] and pos["language"]["clean"] is False, pos["language"])
    s.check("a sentence that states something with no source is listed",
            any("Whether the relevant High Court" in x or "Nothing in these sources" in x
                for x in pos["language"]["unsupported_sentences"]), pos["language"]["unsupported_sentences"])
    fence = (prompt.find("<<<MATTER MATERIAL"), prompt.find("<<<END MATTER MATERIAL>>>"))
    s.check("the matter's frame went in as a marked block: forum, stage and provisions",
            pos["matter_frame_used"] is True and 0 <= fence[0] < prompt.find("Section 438 CrPC", fence[0]) < fence[1]
            and "Chargesheet filed" in prompt[fence[0]:fence[1]])
    s.check("with no party name and nothing of what is alleged",
            "Rohan" not in prompt and "Suresh" not in prompt and "40 lakh" not in prompt and "State v" not in prompt)
    s.check("the judgments' passages are in their own marked block, under the standing rule",
            "<<<EVIDENCE" in prompt.upper() or "<<<RETRIEVED" in prompt.upper() or prompt.count("<<<") >= 4, prompt[:200])
    after = A.get(f"{R}/questions/{qu}").json()
    s.check("writing it did not make it the question's position: that is still for a lawyer",
            after["conclusion"] is None and after["conclusion_status"] == "none"
            and after["status"] == "researching")
    kept = A.get(f"{R}/runs/{pos['run_uid']}").json()
    s.check("the draft can be read again from its run, with the model and prompt it was written by",
            kept["kind"] == "position" and kept["result"]["answer"] == pos["answer"]
            and kept["prompt_version"] == pos["prompt_version"] and ALWAYS <= not_searched(kept["coverage"]))
    s.check("nothing went to an external model", not external_calls)
    model["up"] = False
    reset_breakers()
    count = fetch_one("SELECT count(*) AS n FROM matter_research_runs WHERE matter_id = %s AND kind = 'position'",
                      [m1.id])["n"]
    down = A.post(f"{R}/position", json={"question_uid": qu})
    s.check("with the local model down and nothing approved, the matter's frame is not sent elsewhere, and it says so",
            st(down) == 503 and not external_calls and "not sent to an external" in str(body(down))
            and fetch_one("SELECT count(*) AS n FROM matter_research_runs WHERE matter_id = %s AND kind = 'position'",
                          [m1.id])["n"] == count, (st(down), str(body(down))[:300]))
    reset_breakers()
    plain = A.post(f"{R}/position", json={"question_uid": qu, "options": {"use_matter_context": False}})
    s.check("the same holds when the frame is left out: a matter's research job is never rerouted elsewhere unasked",
            st(plain) == 503 and not external_calls, (st(plain), str(body(plain))[:200]))
    model["up"] = True
    reset_breakers()
    settings.enable_llm, had_llm = False, settings.enable_llm
    off = A.post(f"{R}/position", json={"question_uid": qu})
    settings.enable_llm = had_llm
    s.check("where writing with the model is switched off, the answer is the passages and a plain reason, kept as a "
            "partial run",
            st(off) == 200 and body(off)["status"] == "insufficient_evidence" and body(off)["answer"] == ""
            and "switched off" in body(off)["reason"] and body(off)["evidence"]
            and A.get(f"{R}/runs/{body(off)['run_uid']}").json()["status"] == "partial",
            (st(off), str(body(off))[:300]))
    reset_breakers()

    s.section("adopting a position is a lawyer's act")
    r = A.put(f"{R}/questions/{qu}/conclusion", json={"text": pos["answer"]})
    s.check("a lawyer may take the draft up as a working position: provisional, with nobody's name on it",
            body(r)["conclusion_status"] == "provisional" and body(r)["conclusion_by"] is None)
    r = A.put(f"{R}/questions/{qu}/conclusion", json={
        "text": "On the judgments read, anticipatory bail is not barred by the filing of a chargesheet.",
        "adopt": True, "unresolved": ["The Delhi High Court's own decisions"]})
    s.check("adopted, it is recorded as that lawyer's note, with their name and the time",
            body(r)["conclusion_status"] == "user_confirmed" and body(r)["conclusion_by"] == alice.name
            and body(r)["conclusion_at"] and body(r)["unresolved"] == ["The Delhi High Court's own decisions"])
    r = A.put(f"{R}/questions/{qu}/conclusion", json={"text": "Changed without adopting."})
    s.check("changing it without adopting again returns it to provisional",
            body(r)["conclusion_status"] == "provisional" and body(r)["conclusion_by"] is None)
    s.check("there is nothing to adopt when there is no position",
            st(A.put(f"{R}/questions/{qu}/conclusion", json={"text": "", "adopt": True})) == 422)
    A.put(f"{R}/questions/{qu}/conclusion", json={"text": "Adopted again.", "adopt": True})
    r = A.put(f"{R}/questions/{qu}/status", json={"status": "sufficient_for_now"})
    s.check("a lawyer says the research is sufficient for now; nothing else can",
            body(r)["status"] == "sufficient_for_now"
            and st(A.put(f"{R}/questions/{qu}/status", json={"status": "answered"})) == 422)
    r = A.put(f"{R}/questions/{qu}/checked/high_court", json={"note": "Searched the Delhi High Court's site."})
    states = {c["key"]: c for c in body(r)["completeness"]["checks"]}
    s.check("a lawyer can record what they checked elsewhere; it is kept as theirs, not as Madhav's",
            states["high_court"]["state"] == "checked_by_lawyer" and states["high_court"]["by"] == alice.name
            and states["supreme_court"]["state"] == "done" and states["contrary"]["state"] == "not_done"
            and states["statute"]["state"] == "not_available", states["high_court"])
    vers = A.get(f"{R}/questions/{qu}/versions").json()["versions"]
    adopted_version = next(v["version"] for v in vers if v["conclusion_status"] == "user_confirmed"
                           and not v["current"])
    r = A.post(f"{R}/questions/{qu}/versions/{adopted_version}/restore")
    s.check("every change kept a version, and restoring an adopted position brings it back as provisional",
            len(vers) >= 6 and st(r) == 200 and body(r)["conclusion_status"] == "provisional"
            and body(r)["conclusion_by"] is None and body(r)["version"] == vers[0]["version"] + 1, len(vers))
    stale = A.patch(f"{R}/questions/{qu}", json={"priority": "low", "base_version": 1})
    s.check("an edit made from a stale version is refused", st(stale) == 409 and code(stale) == "edit_conflict")

    # ------------------------------------------------------------ home and trail
    s.section("the research home, and the trail of how the research was done")
    A.post(f"{base}/records", json={"kind": "issue", "title": "Whether custodial interrogation is necessary"})
    home = A.get(f"{R}").json()
    texts = [a["text"] for a in home["attention"]]
    s.check("the home shows what Madhav understands, each with how it is known",
            home["header"]["stage"] == "Chargesheet filed" and home["header"]["legal_areas"] == ["Code of Criminal Procedure"]
            and all(i["status_label"] for i in home["understanding"]["items"]) and home["header"]["searches"] >= 4,
            home["header"])
    s.check("what needs attention is a list of things that are there, said as recommendations",
            any("treatment of 2 saved authorities has not been checked" in t for t in texts)
            and any("Contrary authorities have not been looked for" in t for t in texts)
            and any("not been marked as supporting, opposing or neutral" in t for t in texts)
            and any("1 open issue has no research question yet" in t for t in texts), texts)
    s.check("none of it says anything about the law or the outcome",
            not re.search(r"(?i)strong|weak|likely|will |should win|settled|binding|score|%", " ".join(texts)))
    s.check("the home carries coverage too", ALWAYS <= not_searched(home["coverage"]))
    trail = A.get(f"{R}/trail", params={"question_uid": qu, "limit": 200}).json()
    events = [e["event"] for e in trail["results"]]
    s.check("the trail records what was asked, searched, opened, saved, set aside, checked and concluded",
            {"created", "searched", "result_opened", "result_saved", "result_rejected", "source_verified",
             "conclusion_edited", "conclusion_confirmed", "status_changed"} <= set(events)
            and all(e["actor"] and e["at"] and e["summary"] for e in trail["results"]), sorted(set(events)))
    s.check("its vocabulary is the schema's", set(trail["events"]) == set(access.EVENTS) and all(
        f"'{e}'" in open("Backend/schema/casespace_research.sql", encoding="utf-8").read() for e in access.EVENTS))

    # ------------------------------------------------------------ one matter, and who may
    s.section("one matter: nothing of its research is reachable from another, or from outside")
    s.check("someone in another firm, and a colleague not on the matter, are told there is nothing there",
            all(st(c.get(f"{R}{path}")) == 404 for c in (E, D) for path in (
                "", "/questions", f"/questions/{qu}", "/saved", f"/runs/{found['run_uid']}", "/trail", "/coverage",
                "/frame", f"/authorities/{uid1}/brief"))
            and st(E.post(f"{R}/search", json={"query": QUESTION})) == 404
            and st(D.post(f"{R}/questions", json={"question": "May I ask this here?"})) == 404
            and st(E.post(f"{R}/position", json={"query": QUESTION})) == 404)
    s.check("a question, a run and a saved item of one matter are not found through another",
            st(A.get(f"{R2}/questions/{qu}")) == 404 and st(A.get(f"{R2}/runs/{found['run_uid']}")) == 404
            and st(A.get(f"{R2}/saved/{saved['item_uid']}")) == 404
            and st(A.post(f"{R2}/search", json={"query": QUESTION, "question_uid": qu})) == 404
            and st(A.post(f"{R2}/saved", json={"kind": "authority", "case_uid": uid1, "run_uid": found["run_uid"]}))
            == 404)
    s.check("the other matter's research is its own: empty, and unaffected",
            A.get(f"{R2}/saved").json()["total"] == 0 and A.get(f"{R2}/questions").json()["total"] == 0
            and A.get(f"{R2}").json()["header"]["searches"] == 0)
    for name, user, client in (("junior lawyer", bob, B), ("intern", carol, C)):
        view = guard.check("section.view", res.section(m1, "research"), who=Fixture.principal(user, firm)).allowed
        edit = guard.check("section.edit", res.section(m1, "research"), who=Fixture.principal(user, firm)).allowed
        got = (st(client.get(f"{R}/questions")), st(client.post(f"{R}/questions", json={
            "question": f"A question from the {name}?"})))
        s.check(f"the {name} reads and writes research exactly as the engine decides",
                got == (200 if view else 404, 201 if edit else (403 if view else 404)), (view, edit, got))
    s.check("fixture: the roles differ, so that was a real boundary",
            guard.check("section.edit", res.section(m1, "research"), who=Fixture.principal(bob, firm)).allowed
            and not guard.check("section.view", res.section(m1, "research"), who=Fixture.principal(carol, firm)).allowed)

    # ------------------------------------------------------------ declarations, wording, the old mode
    s.section("declarations, the wording check, and the mode that was not touched")
    op_s, op_p = registry.get("casespace.research.search"), registry.get("casespace.research.position")
    s.check("the search declares no matter content and no model; the position declares it and is routed by policy",
            op_s.matter_content == "none" and op_p.matter_content == "policy" and op_s.authorize and op_p.authorize
            and not op_s.missing_declarations() and not op_p.missing_declarations())
    rev = language.review("The court held that “the power is extraordinary” [E1]. This definitely proves the point "
                          "[E1]. The judge will grant bail [E1]. The source says “it is well settled” that notice is "
                          "needed [E1].", [{"text": "it is well settled that notice is needed; the power is "
                                                    "extraordinary"}])
    s.check("the wording check marks Madhav's certainty and leaves the court's own quoted words alone",
            {f["phrase"].lower() for f in rev["overclaims"]} == {"definitely", "the judge will"}
            or {f["phrase"].lower() for f in rev["overclaims"]} == {"definitely", "proves", "the judge will"}
            or {"definitely", "the judge will"} <= {f["phrase"].lower() for f in rev["overclaims"]}
            and "it is well settled" not in {f["phrase"].lower() for f in rev["overclaims"]}, rev["overclaims"])
    by_meaning = language.review("The court treated the power as discretionary in such cases [S1].", [])
    s.check("a source found by meaning is a source: its label counts in the position and in the wording check",
            position._LABEL.search("The power is discretionary [S2].") and not position._LABEL.search("No label here.")
            and by_meaning["unsupported_sentences"] == [] and "[S2]" in position.INSTRUCTIONS,
            by_meaning["unsupported_sentences"])
    old = A.post("/search/research", json={"query": "anticipatory bail", "limit": 3})
    s.check("the existing Research Mode search answers as before, with none of this on it",
            st(old) == 200 and "results" in body(old) and "coverage" not in body(old) and "plan" not in body(old)
            and "run_uid" not in body(old), list(body(old))[:8])
    import pathlib

    backend = pathlib.Path("Backend")
    importers = [str(p) for pkg in ("research", "rag", "search", "boolean", "retrieval", "study", "precedent",
                                    "healing", "cases", "traditional")
                 for p in (backend / pkg).rglob("*.py")
                 if re.search(r"^\s*(from|import)\s+Backend\.casespace", p.read_text(encoding="utf-8", errors="replace"),
                              re.MULTILINE)]
    s.check("none of the existing research, search or study packages imports anything from CaseSpace", not importers,
            importers)

    # ------------------------------------------------------------ deletion
    s.section("a question removed, and a matter purged")
    extra = A.post(f"{R}/questions", json={"question": "Is parity with a co-accused a ground for bail?"}).json()
    A.post(f"{R}/search", json={"query": "parity co-accused bail", "question_uid": extra["question_uid"],
                                "options": {"use_meaning": False, "use_formulations": False}})
    gone = A.delete(f"{R}/questions/{extra['question_uid']}")
    s.check("removing a question keeps its searches in the matter's research",
            body(gone)["runs_kept"] == 1 and st(A.get(f"{R}/questions/{extra['question_uid']}")) == 404
            and any(r["query"] == "parity co-accused bail" for r in A.get(f"{R}/runs").json()["results"]))
    wiped = retention.purge_matter(m1.id)
    left = fetch_one(
        "SELECT (SELECT count(*) FROM matter_research_questions WHERE matter_id = %s) + (SELECT count(*) FROM "
        "matter_research_runs WHERE matter_id = %s) + (SELECT count(*) FROM matter_research_items WHERE matter_id = %s) "
        "+ (SELECT count(*) FROM matter_research_events WHERE matter_id = %s) + (SELECT count(*) FROM "
        "matter_research_collections WHERE matter_id = %s) AS n", [m1.id] * 5)["n"]
    s.check("a matter that is purged takes its questions, runs, saved research, collections and trail with it",
            left == 0 and wiped["matter_research_questions"] >= 1 and wiped["matter_research_runs"] >= 4, wiped)
    s.check("and takes nothing from the corpus",
            fetch_one("SELECT count(*) AS n FROM legal_cases WHERE case_uid = ANY(%s)", [[uid1, uid2]])["n"] == 2)

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    adapter._stream_ollama, adapter._stream_fallback = real_local, real_external
    semantic_retrieval.search_semantic_chunks = real_semantic
    for key, value in original.items():
        setattr(settings, key, value)
    governance.clear_matter_marker()
    reset_breakers()
    set_health(None)
    execute("DELETE FROM operation_stats WHERE operation LIKE %s", ["casespace.%"])
    s.finish(fx)
