"""Research search as pages of one ranked list, and the index underneath it.

Until this suite existed a search limited the *passages* it matched and grouped
them into judgments afterwards. Three things followed, each visible to a user:

* a page of 100 held 52 judgments for one query and 67 for another, and nothing
  said how many there were in all — the results header could only read "67+";
* every strategy applied the page offset on its own, so page two repeated
  judgments from page one;
* adding a keyword could *raise* the number of judgments shown, while the screen
  told people that adding keywords narrows.

And underneath: every search tokenised every paragraph in the corpus, because
the query matched an expression instead of the stored, indexed vector column —
40 to 70 seconds for any search, and again for every further page.

What has to hold now:

* `limit` counts judgments, each carrying its best passages;
* a search is one ordered list; pages are slices of it, never overlap, and the
  response says where it ends and how many judgments matched;
* a further page is cut from the list already ranked, not searched for again —
  and a list rebuilt later comes out in the same order;
* adding a keyword does not add judgments;
* the stored vector finds what the inline expression found;
* boolean search uses the same index.

Reads the corpus; writes only the search-learning rows a search records, which
are removed at the end.

    python Backend/scratchpad/search_paging_check.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import Suite  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from Backend.boolean.executor import boolean_search  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.models import SearchFilters  # noqa: E402
from Backend.main import app  # noqa: E402
from Backend.rag import router as rag_router  # noqa: E402
from Backend.search import research_search_service as svc  # noqa: E402
from Backend.search.fuzzy_title_search import fuzzy_title_search  # noqa: E402
from Backend.search.phrase_search import exact_phrase_search  # noqa: E402
from Backend.utils.sanitize import mask_case_uids  # noqa: E402

init_pool()
s = Suite("search-paging")
client = TestClient(app)

LEARNING_MARK = int(fetch_one("SELECT COALESCE(max(id), 0) AS m FROM search_learning_events")["m"])

TOPIC = "anticipatory bail"
NARROWER = "Supreme Court anticipatory bail"
BROAD = "Supreme Court"
QUERIES = (TOPIC, NARROWER, BROAD, "Section 438")


def page(query: str, *, limit: int = 100, offset: int = 0, path: str = "/search/research") -> dict:
    res = client.post(path, json={"query": query, "limit": limit, "offset": offset})
    return res.json() if res.status_code == 200 else {"__status__": res.status_code, "results": []}


def everything(query: str) -> tuple[list[dict], list[dict]]:
    """Every page of a search, as (pages, results)."""
    pages, results, offset = [], [], 0
    while True:
        body = page(query, offset=offset)
        pages.append(body)
        results.extend(body.get("results") or [])
        if not body.get("has_more") or len(pages) > 30:
            return pages, results
        offset = body["next_offset"]


def uids(rows) -> list[str]:
    return [r.get("case_uid") for r in rows]


try:
    svc.clear_ranked_cache()

    # ---------------------------------------------------------------- a page
    s.section("a page is judgments, not passages")
    started = time.time()
    first = page(TOPIC, limit=25)
    built_s = time.time() - started
    rows = first.get("results") or []
    s.check("asking for 25 returns 25 judgments", len(rows) == 25 and first.get("total_returned") == 25, len(rows))
    s.check("…each a different judgment", len(set(uids(rows))) == 25)
    s.check("…each with its best passages, at most three",
            all(1 <= len(r.get("paragraphs") or []) <= svc.PASSAGES_PER_CASE for r in rows),
            [len(r.get("paragraphs") or []) for r in rows][:8])
    s.check("…and the number of passages that matched in it",
            all(int(r.get("passage_count") or 0) >= len(r.get("paragraphs") or []) for r in rows))
    s.check("a result does not carry whole paragraphs, only snippets",
            all("para_text" not in r for r in rows) and all(len(p.get("snippet") or "") < 2000
                                                            for r in rows for p in r.get("paragraphs") or []))
    s.check("the response keeps the fields it always had",
            all(k in first for k in ("query", "mode", "total_returned", "results", "diagnostics", "latency_ms")),
            sorted(first))
    s.check("it says how many judgments matched, and that there are more",
            isinstance(first.get("total_cases"), int) and first["total_cases"] > 25 and first.get("has_more") is True
            and first.get("next_offset") == 25, {k: first.get(k) for k in ("total_cases", "has_more", "next_offset")})
    s.check("a limit of 101 is still refused",
            client.post("/search/research", json={"query": TOPIC, "limit": 101}).status_code == 422)

    # ----------------------------------------------------------- the whole list
    s.section("pages are slices of one list")
    pages, results = everything(TOPIC)
    total = pages[0].get("total_cases")
    s.check("paging to the end reaches every judgment that matched",
            pages[0].get("total_is_floor") is False and len(results) == total, (len(results), total))
    s.check("no judgment appears on two pages", len(set(uids(results))) == len(results),
            len(results) - len(set(uids(results))))
    s.check("every page but the last is full, and says where the next begins",
            all(len(p["results"]) == 100 and p["has_more"] and p["next_offset"] == 100 * (i + 1)
                for i, p in enumerate(pages[:-1])), [(len(p["results"]), p.get("next_offset")) for p in pages])
    s.check("the last page says it is the last", pages[-1]["has_more"] is False and pages[-1]["next_offset"] is None,
            {k: pages[-1].get(k) for k in ("has_more", "next_offset")})
    s.check("the total is the same on every page", {p.get("total_cases") for p in pages} == {total})
    beyond = page(TOPIC, offset=total + 50)
    s.check("a page past the end is empty and says so",
            beyond.get("results") == [] and beyond.get("has_more") is False, beyond.get("total_returned"))
    direct = fetch_one(
        "SELECT count(DISTINCT p.case_id) AS n FROM legal_paragraphs p "
        "WHERE p.search_vector @@ websearch_to_tsquery('english', immutable_unaccent(%s))", [TOPIC])["n"]
    s.check("the total is not less than a direct count of judgments with a matching paragraph",
            total >= direct, (total, direct))
    scores = [float(r.get("score") or 0) for r in results]
    s.check("the list is in order of score from first page to last", scores == sorted(scores, reverse=True))

    # ------------------------------------------------------------ further pages
    s.section("a further page is not searched for again")
    second = pages[1] if len(pages) > 1 else {}
    diag = second.get("diagnostics") or {}
    s.check("page two reuses the list page one ranked", diag.get("ranked_list") == "reused", diag.get("ranked_list"))
    s.check("…running no strategy but the ranking", sorted(diag.get("phase_ms") or {}) == ["ranking"],
            sorted(diag.get("phase_ms") or {}))
    # `or 1e9` would read a truthful 0.0 as "absent" and fail the fastest
    # possible page, so a missing figure is told from a zero one explicitly.
    latency = second.get("latency_ms")
    s.check("…in a fraction of a second", latency is not None and latency < 1000, latency)
    svc.clear_ranked_cache()
    rebuilt = page(TOPIC, offset=100)
    s.check("a list rebuilt later (a restart, another process) comes out in the same order",
            (rebuilt.get("diagnostics") or {}).get("ranked_list") == "built"
            and uids(rebuilt.get("results") or []) == uids(second.get("results") or []))
    s.check("the first page of a topic is built in seconds, not a minute", built_s < 15, f"{built_s:.2f}s")

    # ---------------------------------------------------------------- narrowing
    s.section("adding a keyword does not add judgments")
    _, narrower = everything(NARROWER)
    narrow_total = page(NARROWER)["total_cases"]
    s.check(f"'{NARROWER}' matches no more judgments than '{TOPIC}'", narrow_total <= total, (narrow_total, total))
    s.check("…and every one of them is among the broader search's", set(uids(narrower)) <= set(uids(results)),
            len(set(uids(narrower)) - set(uids(results))))
    with_filter = client.post("/search/research", json={"query": TOPIC, "limit": 100, "filters": {"year_from": 2015}}).json()
    s.check("a filter narrows the same way, and is a different list from the unfiltered one",
            with_filter["total_cases"] <= total
            and all(int(r.get("judgment_year") or 0) >= 2015 for r in with_filter["results"]),
            with_filter.get("total_cases"))

    # -------------------------------------------------------------------- broad
    s.section("a search that matches most of the corpus says what it is not showing")
    started = time.time()
    broad = page(BROAD)
    broad_s = time.time() - started
    s.check("it is answered inside its time limit", broad.get("__status__") is None and broad_s < 90, f"{broad_s:.1f}s")
    s.check("the total is reported as a floor", broad.get("total_is_floor") is True
            and broad.get("total_cases", 0) > svc.CANDIDATE_CASES, {k: broad.get(k) for k in ("total_cases", "total_is_floor")})
    deep = page(BROAD, offset=svc.CANDIDATE_CASES - 100)
    s.check("the list holds the best thousand, and paging reaches them without another search",
            len(deep.get("results") or []) == 100 and (deep.get("diagnostics") or {}).get("ranked_list") == "reused",
            (len(deep.get("results") or []), (deep.get("diagnostics") or {}).get("ranked_list")))

    # ------------------------------------------------------------ identity hits
    s.section("a citation still ends the search early, on every page")
    cited = fetch_one("SELECT case_uid, primary_citation FROM legal_cases WHERE primary_citation ~ %s "
                      "ORDER BY id LIMIT 1", [r"^\(\d{4}\) \d+ SCC \d+$"]) or \
        fetch_one("SELECT case_uid, primary_citation FROM legal_cases WHERE length(primary_citation) > 10 ORDER BY id LIMIT 1")
    if cited:
        hit = page(cited["primary_citation"])
        # Among the first few, not necessarily first: a judgment that lists the
        # citation among its own scores the same as the one that bears it.
        s.check("an exact citation finds its judgment",
                str(cited["case_uid"]) in uids(hit.get("results") or [])[:5]
                and all("citation" in (r.get("match_types") or []) for r in hit.get("results") or []),
                cited["primary_citation"])
        s.check("…and says the search stopped there",
                bool((hit.get("diagnostics") or {}).get("early_exit")) and hit.get("has_more") is False,
                (hit.get("diagnostics") or {}).get("early_exit"))
        later = page(cited["primary_citation"], offset=100)
        s.check("a further page of it is empty rather than a different search",
                later.get("results") == [] and bool((later.get("diagnostics") or {}).get("early_exit")))
    else:
        s.check("a judgment with a citation exists to test with", False)

    # ---------------------------------------------------------------- the index
    s.section("the stored vector finds what the inline expression found")
    sample = [int(r["case_id"]) for r in results[:60] if r.get("case_id")]
    stored = {r["id"] for r in fetch_all(
        "SELECT p.id FROM legal_paragraphs p WHERE p.case_id = ANY(%s) "
        "AND p.search_vector @@ websearch_to_tsquery('english', immutable_unaccent(%s))", [sample, TOPIC])}
    inline = {r["id"] for r in fetch_all(
        "SELECT p.id FROM legal_paragraphs p WHERE p.case_id = ANY(%s) "
        "AND to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')) @@ websearch_to_tsquery('english', %s)",
        [sample, TOPIC])}
    s.check("the same paragraphs match, across sixty judgments", stored == inline and len(stored) > 0,
            (len(stored), len(inline), len(stored ^ inline)))
    plan = " ".join(str(list(r.values())[0]) for r in fetch_all(
        "EXPLAIN SELECT p.id FROM legal_paragraphs p "
        "WHERE p.search_vector @@ websearch_to_tsquery('english', immutable_unaccent(%s))", [TOPIC]))
    s.check("and the planner answers it from the index", "idx_paragraphs_fts" in plan and "Seq Scan" not in plan, plan[:160])

    # ---------------------------------------------------------- title and phrase
    s.section("title and phrase matching")
    titles = fuzzy_title_search("State of Punjab", None, limit=50, trigram=False)
    s.check("a topic's title match is a substring match: every hit contains the words",
            len(titles) > 0 and all("state of punjab" in " ".join(str(t.get(k) or "") for k in
                                    ("case_title", "petitioner", "respondent")).lower() for t in titles), len(titles))
    odd = page("zzqx-paging-check nothing-matches-this")
    s.check("a query nothing matches still answers, with an empty list and a zero total",
            odd.get("results") == [] and odd.get("total_cases") == 0 and odd.get("has_more") is False, odd.get("total_cases"))
    quoted = exact_phrase_search("anticipatory bail", None, limit=20)
    s.check("a quoted phrase matches paragraphs that contain it word for word",
            len(quoted) > 0 and all(r.get("paragraph_id") for r in quoted), len(quoted))
    phrased = page('"anticipatory bail" cancellation', limit=20)
    s.check("…and a search with a quoted phrase runs that strategy",
            "exact_phrase" in ((phrased.get("diagnostics") or {}).get("phase_ms") or {})
            and len(phrased.get("results") or []) > 0, sorted((phrased.get("diagnostics") or {}).get("phase_ms") or {}))

    # ------------------------------------------------------------------ boolean
    s.section("boolean search uses the same index")
    started = time.time()
    narrow = boolean_search("anticipatory AND bail AND cancellation", None, 50, 0)
    narrow_s = time.time() - started
    s.check("a narrow boolean query answers in seconds", not narrow.get("warnings") and narrow_s < 15
            and narrow.get("total_returned", 0) > 0, f"{narrow_s:.2f}s, {narrow.get('total_returned')} rows")
    para_ids = sorted({r["paragraph_id"] for r in narrow["results"] if r.get("paragraph_id")})
    still = {r["id"] for r in fetch_all(
        "SELECT p.id FROM legal_paragraphs p WHERE p.id = ANY(%s) AND "
        "to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')) @@ to_tsquery('english', %s)",
        [para_ids, narrow["tsquery"]])}
    s.check("every paragraph it returns also matches the inline expression it replaced",
            still == set(para_ids) and len(para_ids) > 0, (len(still), len(para_ids)))
    s.check("its rows keep their shape",
            all(k in narrow["results"][0] for k in ("case_uid", "case_title", "score", "match_type", "snippet",
                                                    "paragraph_id", "paragraph_number", "page_number")),
            sorted(narrow["results"][0]))
    started = time.time()
    wide = boolean_search("bail", None, 50, 0)
    wide_s = time.time() - started
    print(f"        (a single broad term, 'bail': {wide_s:.1f}s; this was measured at about 116s)")
    s.check("a single broad term no longer takes minutes", not wide.get("warnings") and wide_s < 60, f"{wide_s:.1f}s")
    over_http = client.post("/boolean/search", json={"query": "anticipatory AND bail", "limit": 5})
    s.check("the route answers as before", over_http.status_code == 200
            and all(k in over_http.json() for k in ("query", "tsquery", "terms", "total_returned", "results")))

    # ------------------------------------------------- the expression IS the filter
    #
    # Boolean Search no longer has a filter panel, so the query language carries
    # the axes instead. The claim worth testing is equivalence: a field term must
    # narrow exactly as the panel's value did, not approximately.
    s.section("a field term written in the query narrows like the filter it replaced")
    plain = boolean_search("bail AND murder", None, 50, 0)
    written = boolean_search("bail AND murder AND year:2018", None, 50, 0)
    filtered = boolean_search("bail AND murder", SearchFilters(year_from=2018, year_to=2018), 50, 0)
    uids = lambda r: {x["case_uid"] for x in r["results"]}  # noqa: E731
    s.check("`year:2018` returns exactly what filters={year_from,year_to} returns",
            uids(written) == uids(filtered) and len(uids(written)) > 0,
            (written.get("total_returned"), filtered.get("total_returned")))
    s.check("…and it really narrowed, rather than being ignored",
            uids(written) != uids(plain)
            and {r["judgment_year"] for r in written["results"]} == {2018},
            sorted({r["judgment_year"] for r in written["results"]}))
    ranged = boolean_search("bail AND murder AND year:2015-2019", None, 50, 0)
    s.check("a year range narrows to that range",
            ranged.get("total_returned", 0) > 0
            and {r["judgment_year"] for r in ranged["results"]} <= {2015, 2016, 2017, 2018, 2019},
            sorted({r["judgment_year"] for r in ranged["results"]}))
    court = boolean_search("bail AND murder AND court:SC", None, 50, 0)
    s.check("`court:SC` returns exactly what filters={court_code} returns",
            uids(court) == uids(boolean_search("bail AND murder", SearchFilters(court_code="SC"), 50, 0)),
            court.get("total_returned"))
    s.check("the field term is lifted out of the text query, not searched as a word",
            written.get("tsquery") == plain.get("tsquery"),
            (written.get("tsquery"), plain.get("tsquery")))

    # Each of these used to run and answer with a confident nothing. A refusal
    # that names the reason is the whole point: `judge:` cannot work because the
    # corpus's judge names are not in a searchable form, and `W/5` was searched
    # as the literal word "w5".
    s.section("and what the corpus cannot answer is refused by name, not silently")
    for query, expect in (
        ("bail AND judge:Khanna", "judge"),
        ("bail AND act:contract", "act"),
        ("bail AND section:438", "section"),
        ("breach W/5 trust", "proximity"),
        ("constitu*", "wildcard"),
        ("bail OR year:2018", "narrows the whole search"),
        ("year:2018", "at least one word"),
    ):
        out = boolean_search(query, None, 5, 0)
        warning = " ".join(out.get("warnings") or [])
        s.check(f"{query!r} is refused, and says why",
                out.get("total_returned") == 0 and out.get("tsquery") is None
                and expect in warning,
                warning[:90])

    # ------------------------------------------------------- the flagged routes
    s.section("evidence keeps its judgment, prose keeps no ids")
    uid = "123e4567-e89b-42d3-a456-426614174000"
    cleaned = mask_case_uids({"evidence": [{"case_uid": uid, "paragraph_uid": uid, "text": f"see {uid} for more"}],
                              "note": f"about {uid}"})
    s.check("a `case_uid` field passes through", cleaned["evidence"][0]["case_uid"] == uid)
    s.check("a paragraph id still passes through", cleaned["evidence"][0]["paragraph_uid"] == uid)
    s.check("an id inside text is masked", uid not in cleaned["evidence"][0]["text"] and uid not in cleaned["note"])

    s.section("a streamed answer is sectioned only when its style is")
    real_stream, real_pack = rag_router.stream_llm_answer, rag_router.build_context_pack
    asked: list[str] = []

    def scripted(query, evidence, *, style="research", priority=None):
        asked.append(query)
        yield from ("## Key principle\n", "A court may grant it. ", "[E1]\n", "## Why it matters\n", "It protects liberty. [E1]")

    rag_router.stream_llm_answer = scripted
    rag_router.build_context_pack = lambda *a, **k: {
        "evidence": [{"evidence_id": "E1", "case_uid": uid, "case_title": "A v. B", "text": "text"}],
        "semantic_chunks": [], "search": {"results": [], "diagnostics": {}}}
    try:
        study = list(rag_router.stream_frames(rag_router.RagRequest(query="what is bail", style="study")))
        research = list(rag_router.stream_frames(rag_router.RagRequest(query="what is bail", style="research")))
    finally:
        rag_router.stream_llm_answer, rag_router.build_context_pack = real_stream, real_pack
    study_sections = [d for e, d in study if e == "section"]
    s.check("a study-style stream is told nothing about nine sections",
            study[0][1].get("sections") == ["Answer"] and asked[0] == "what is bail", (study[0][1].get("sections"), asked[0][:60]))
    s.check("…and arrives as one answer, its own headings left inside it",
            len(study_sections) == 1 and study_sections[0]["section"] == "Answer"
            and "## Why it matters" in study_sections[0]["content"], [x["section"] for x in study_sections])
    s.check("a research-style stream is still asked for the nine sections",
            len(research[0][1].get("sections") or []) == 9 and "Key Points" in asked[1], research[0][1].get("sections"))
    s.check("both end with done", study[-1] == ("done", {"status": "complete"}) and research[-1][0] == "done")

    s.section("/chat does not pass a search off as study")
    chat_study = client.post("/chat", json={"query": "zzqx-paging-check chat", "mode": "study"})
    chat_research = client.post("/chat", json={"query": "zzqx-paging-check chat", "mode": "research"})
    s.check("mode study still answers", chat_study.status_code == 200, chat_study.text[:120])
    s.check("…and says it only searched, and where a study question is answered",
            (chat_study.json().get("study") or {}) == {"answered": False, "use": "/study/answer/stream"},
            chat_study.json().get("study"))
    s.check("mode research says nothing of the kind", "study" not in chat_research.json())
finally:
    svc.clear_ranked_cache()
    try:
        # Only what this run recorded: rows newer than the mark, in this suite's
        # own context. These are ordinary queries; a person's own earlier
        # searches for the same words are theirs and stay.
        execute("DELETE FROM search_learning_events WHERE id > %s AND organization_id = %s AND user_id = %s",
                [LEARNING_MARK, s.tenant.organization_id, s.tenant.user_id])
    except Exception as exc:  # noqa: BLE001
        print(f"  (search_learning_events cleanup failed: {type(exc).__name__}: {exc})")

s.finish()
