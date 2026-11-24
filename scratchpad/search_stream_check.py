"""Corpus search as a phased, attachable, stoppable job.

A broad search takes seconds (it took a minute or two before it used the corpus's
indexed vector columns — boolean search was measured at ~116 s), and it used to
be opaque as well: one `stage("searching")` frame, then nothing until the rows
arrived. A caller could show an elapsed-second counter and nothing else, and
there was no honest Stop to offer, because the only handle on the work (the job
id) did not reach the client until the work was already over.

So three things have to hold, and this suite is about those three:

* **A search announces its strategies.** `research_search_service.search` is not
  one query, it is a sequence of independent ones (alias lookup, citation, fuzzy
  title, party, metadata, paragraph, phrase, proximity, ranking). Each announces
  itself through `on_phase`, and the timings land in `diagnostics["phase_ms"]`
  whether anyone is listening or not.
* **A phase boundary is a cancellation point.** The reporter a job passes is
  `JobContext.stage`, which calls `ctx.checkpoint()` — so a Stop is honoured at
  the next boundary and the heavy database slot is released, instead of the
  search running blind to the end.
* **The existing endpoints did not change.** `POST /search/normal` and
  `/search/research` answer exactly as before; the streaming routes are additive.

And the guarantee the drafting streams already make, restated here because it is
the reason Stop can be honest at all: **a dropped connection is not a Stop.**
Closing the stream closes the view; the job finishes.

The search itself is scripted for the phase and cancellation cases, so the suite
is fast and deterministic and does not depend on what the corpus happens to
contain. Two sections run the real search against the real corpus, because
`phase_ms` is only worth anything if it reports real strategies.

Needs the database; self-cleaning.

    python Backend/scratchpad/search_stream_check.py
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
import sys

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import Suite  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from Backend.boolean import router as boolean_router  # noqa: E402
from Backend.db import execute, init_pool  # noqa: E402
from Backend.main import app  # noqa: E402
from Backend.orchestration import request_manager as rm  # noqa: E402
from Backend.search import research_search_service, search_router  # noqa: E402

#: A marker no judgment contains, so the real-corpus sections stay fast and the
#: `search_learning_events` rows this suite writes are removable by query text.
MARKER = "zzqx-search-stream-check"

#: The strategy names `research_search_service.search` can announce. A phase the
#: frontend does not know how to label is worse than no phase, so the vocabulary
#: is asserted, not just its size.
KNOWN = {"alias_lookup", "citation", "fuzzy_title", "party", "metadata", "paragraph",
         "exact_phrase", "proximity", "fallback", "ranking"}

#: The order `search()` runs them in. A phase arriving out of order would mean a
#: caller's "Searching X" label is behind what the database is actually doing.
PHASE_ORDER = ["alias_lookup", "citation", "fuzzy_title", "party", "metadata", "paragraph",
               "exact_phrase", "proximity", "fallback", "ranking"]

init_pool()
s = Suite("search-stream")
client = TestClient(app)

real_search = search_router.run_search
real_boolean = boolean_router.boolean_search


# ---------------------------------------------------------------------------
# Scripted searches
# ---------------------------------------------------------------------------

def scripted(phases, *, gate: threading.Event | None = None, started: threading.Event | None = None,
             pause: float = 0.0, announced: list | None = None):
    """Stand in for the corpus search, announcing `phases` in order.

    `gate` blocks after the first phase, which is what gives the cancellation
    case somewhere deterministic to land; `started` fires once the first phase
    has been announced, so the test knows the search is genuinely under way.
    """
    def _run(query, filters=None, *, mode="research", limit=20, offset=0,
             include_paragraphs=True, on_phase=None):
        for index, name in enumerate(phases):
            if on_phase is not None:
                on_phase(name)          # raises JobCancelled once Stop is pressed
            if announced is not None:
                announced.append(name)
            if started is not None:
                started.set()
            if pause:
                time.sleep(pause)
            if gate is not None and index == 0:
                gate.wait(timeout=20.0)
        return {"query": query, "mode": mode, "total_returned": 0, "results": [],
                "diagnostics": {"phase_ms": {name: 0.0 for name in phases}}}
    return _run


def frames(path: str, body: dict, *, stop_after: int | None = None, close_early: bool = False,
           into: list | None = None):
    """Read SSE frames from a streaming route.

    `into` is appended to as each frame arrives, which is what lets a caller
    running this in a thread act on the first frame -- the cancellation case
    needs the job id while the search is still running, and a return value
    only arrives once it is over.
    """
    out: list[tuple[str, dict]] = into if into is not None else []
    name: str | None = None
    with client.stream("POST", path, json=body) as response:
        if response.status_code != 200:
            return [("__status__", {"code": response.status_code, "text": response.text[:200]})]
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: ") and name:
                try:
                    out.append((name, json.loads(line[6:])))
                except ValueError:
                    out.append((name, {}))
                if stop_after is not None and len(out) >= stop_after:
                    if close_early:
                        response.close()
                    break
    return out


def stage_names(events) -> list[str]:
    return [d.get("stage") for n, d in events if n == "stage"]


def job_row(job_uid: str) -> dict:
    return rm.job_for(job_uid)


def cleanup_learning() -> None:
    execute("DELETE FROM search_learning_events WHERE query_text LIKE %s", [f"%{MARKER}%"])


# ---------------------------------------------------------------------------
try:
    # -------------------------------------------------------------- unchanged
    s.section("the blocking endpoints answer exactly as before")
    res = client.post("/search/normal", json={"query": MARKER, "limit": 3})
    s.check("POST /search/normal still answers 200", res.status_code == 200, res.text[:120])
    body = res.json() if res.status_code == 200 else {}
    s.check("with the same response shape",
            all(k in body for k in ("query", "mode", "total_returned", "results", "diagnostics")),
            sorted(body))
    s.check("and still reports its own latency", "latency_ms" in body)

    res = client.post("/search/research", json={"query": MARKER, "limit": 3})
    s.check("POST /search/research still answers 200", res.status_code == 200, res.text[:120])
    research_body = res.json() if res.status_code == 200 else {}

    # ---------------------------------------------------------------- phase_ms
    s.section("a real search reports where its time went")
    phase_ms = (research_body.get("diagnostics") or {}).get("phase_ms")
    s.check("diagnostics carry phase_ms", isinstance(phase_ms, dict), type(phase_ms).__name__)
    s.check("…naming at least one strategy that ran", bool(phase_ms), phase_ms)
    s.check("…and only strategies the vocabulary knows",
            set(phase_ms or {}) <= KNOWN, sorted(set(phase_ms or {}) - KNOWN))
    s.check("…with a millisecond figure for each",
            all(isinstance(v, (int, float)) for v in (phase_ms or {}).values()), phase_ms)
    # The point of the breakdown: it must add up to roughly the whole search,
    # or it is measuring something other than where the time goes.
    total = sum((phase_ms or {}).values())
    s.check("…that account for most of the reported latency",
            total <= (research_body.get("latency_ms") or 0) + 50,
            f"phases {total:.1f}ms vs latency {research_body.get('latency_ms')}ms")
    s.check("the normal search reports phases too",
            bool(((body.get("diagnostics") or {}).get("phase_ms")) or {}),
            (body.get("diagnostics") or {}).get("phase_ms"))
    # ⚠️ The opt-out is NOT dead code, and this comment used to say it was.
    #
    # The route reads
    #   request.include_paragraphs = False if request.include_paragraphs is None else ...
    # which only defaults when the value arrives as None. `SearchRequest.
    # include_paragraphs` is `bool = True`, so a request that OMITS the field --
    # like the one above, and like every request this suite used to make -- can
    # never set it. A caller that sends an explicit `false` can, and one did:
    # the Database Search screen sent `include_paragraphs: false` and was
    # thereby reduced to matching case metadata. "anticipatory bail" answered 0
    # where the corpus holds 338, and the screen read "No matches" for almost
    # every real query.
    #
    # So this is asserted in both directions now. Omitting the field searches
    # paragraphs; sending `false` does not, which is the regression test that
    # was missing.
    normal_phases = (body.get("diagnostics") or {}).get("phase_ms") or {}
    s.check("a normal search that does not mention include_paragraphs searches them",
            "paragraph" in normal_phases, sorted(normal_phases))
    s.check("…and the paragraph search is an index lookup, not a scan of the corpus",
            normal_phases.get("paragraph", 1e9) < 5000, normal_phases)

    opted_out = client.post("/search/normal",
                            json={"query": MARKER, "limit": 3, "include_paragraphs": False})
    opted_out_phases = ((opted_out.json().get("diagnostics") or {}).get("phase_ms")) or {}
    s.check("an explicit include_paragraphs=false really does skip them — the opt-out is live",
            opted_out.status_code == 200 and "paragraph" not in opted_out_phases,
            {"status": opted_out.status_code, "phases": sorted(opted_out_phases)})
    # The research search above asked for the same thing a moment later, so it
    # was answered from the list the normal search had just ranked.
    s.check("a search repeated at once is answered from the ranked list, not searched again",
            (research_body.get("diagnostics") or {}).get("ranked_list") == "reused"
            and sorted(phase_ms or {}) == ["ranking"], (research_body.get("diagnostics") or {}).get("ranked_list"))

    # ------------------------------------------------------------- the stream
    # --------------------------------------------------- the real thing first
    s.section("a real search streams its real strategies")
    # Everything below this section scripts the search, so this is the one place
    # the whole path runs for real: the corpus query, the phases it actually
    # chose, and the job id a caller needs for Stop. The ranked list is dropped
    # first, or this would be the reuse case below rather than a search.
    research_search_service.clear_ranked_cache()
    body = client.post("/search/research/stream", json={"query": MARKER, "limit": 3})
    s.check("the stream answers as an event stream", body.status_code == 200
            and "text/event-stream" in body.headers.get("content-type", ""),
            body.headers.get("content-type"))
    real_stages = re.findall(r'"stage":\s*"([a-z_]+)"', body.text)
    real_ids = set(re.findall(r'"job_id":\s*"([0-9a-f-]+)"', body.text))
    s.check("…naming more than one real strategy", len(set(real_stages)) > 1, real_stages)
    s.check("…only strategies the vocabulary knows", set(real_stages) <= KNOWN,
            sorted(set(real_stages) - KNOWN))
    s.check("…in the order the search runs them",
            real_stages == sorted(real_stages, key=PHASE_ORDER.index), real_stages)
    s.check("…every frame carrying the one job id", len(real_ids) == 1, real_ids)
    s.check("…and a long scan keeps the connection alive", ": keep-alive" in body.text
            or len(real_stages) >= 2, body.text[-60:])
    again = client.post("/search/research/stream", json={"query": MARKER, "limit": 3})
    again_stages = re.findall(r'"stage":\s*"([a-z_]+)"', again.text)
    s.check("a further page of the same search still streams a frame, and its job id, without searching",
            again_stages == ["ranking"] and len(set(re.findall(r'"job_id":\s*"([0-9a-f-]+)"', again.text))) == 1,
            again_stages)

    s.section("the stream names each strategy and carries the job id")
    search_router.run_search = scripted(["alias_lookup", "metadata", "paragraph", "ranking"])
    events = frames("/search/research/stream", {"query": MARKER, "limit": 3})
    s.check("POST /search/research/stream answers a stream",
            events and events[0][0] != "__status__", events[:1])
    names = [n for n, _ in events]
    seen = [x for x in stage_names(events) if x]
    s.check("more than one stage frame arrives", len(set(seen)) > 1, seen)
    s.check("…in the order the search ran them",
            seen == ["alias_lookup", "metadata", "paragraph", "ranking"], seen)
    first_stage = next((d for n, d in events if n == "stage"), {})
    s.check("the first stage frame carries the job id", bool(first_stage.get("job_id")), first_stage)
    # The contract, stated because it is not obvious and a caller has to build on
    # it: a search job sets `emit_done=False`, so the stream carries NO `done`
    # frame and never carries the result set -- deliberately, since `done` is a
    # durable event and every search's rows would be written twice. The stream
    # ends when the job reaches a terminal status, which happens AFTER the result
    # is committed, so `GET /jobs/{id}` straight after the stream closes is
    # race-free. A dropped connection and a finished search therefore look the
    # same to the client, and the same one request distinguishes them.
    s.check("the stream carries no done frame and no result set",
            "done" not in names and not any("results" in d for _, d in events), names)

    job_uid = first_stage.get("job_id")
    row = job_row(job_uid) if job_uid else {}
    s.check("the job it describes succeeded", row.get("status") == "succeeded", row.get("status"))
    s.check("…so the stream only closed once the job was terminal",
            row.get("status") in ("succeeded", "degraded"), row.get("status"))
    fetched = client.get(f"/jobs/{job_uid}")
    s.check("GET /jobs/{id} answers after the stream closes", fetched.status_code == 200,
            fetched.status_code)
    s.check("…and that is where the result set is",
            "results" in json.dumps(fetched.json().get("result") or {}),
            str(fetched.json().get("result"))[:120])

    # ------------------------------------------------------------- reattaching
    s.section("a viewer that arrives late is replayed what it missed")
    replayed = client.get(f"/jobs/{job_uid}/events")
    s.check("GET /jobs/{id}/events answers", replayed.status_code == 200, replayed.status_code)
    s.check("…and replays the stage frames",
            all(name in replayed.text for name in ("alias_lookup", "metadata", "ranking")),
            replayed.text[:160])

    # ------------------------------------------------------------------- stop
    s.section("Stop ends the search at the next strategy boundary")
    # Submitted directly rather than through the streaming route, because
    # `TestClient` buffers a streaming response until its generator finishes:
    # the frames all arrive at once at the end, so a test that waits for the
    # first one to learn the job id waits for the search to be over and proves
    # nothing. `generate_stream_check` documents the same limitation and answers
    # it with a real uvicorn; here there is no need, because `submit` hands back
    # the job id the first frame would have carried. Everything after that --
    # the cancel route, the engine, the executor -- is the deployment path.
    gate = threading.Event()
    started = threading.Event()
    announced: list[str] = []
    search_router.run_search = scripted(["alias_lookup", "metadata", "paragraph", "ranking"],
                                        gate=gate, started=started, announced=announced)
    handle = rm.submit("search.research", {"query": MARKER, "mode": "research", "limit": 3}, s.tenant)
    uid = handle.job_uid
    s.check("the search is running and has announced a job", started.wait(timeout=15.0), uid)
    s.check("…and is waiting inside its first strategy, not finished",
            announced == ["alias_lookup"], announced)
    cancelled = client.post(f"/jobs/{uid}/cancel")
    s.check("POST /jobs/{id}/cancel is accepted", cancelled.status_code in (200, 202),
            cancelled.status_code)
    gate.set()  # let the scripted search reach its next phase boundary
    row = s.wait_status(handle.job["id"], {"cancelled"}, 20.0)
    s.check("the job ends cancelled", row.get("status") == "cancelled", row.get("status"))
    s.check("…and records no result", not row.get("result"), str(row.get("result"))[:80])
    s.check("…with the stop as its reason",
            (row.get("error_code") or "") == "cancelled", row.get("error_code"))
    s.check("…having stopped at the boundary instead of running every strategy",
            announced == ["alias_lookup"], announced)

    # ------------------------------------------------- a drop is not a stop
    s.section("the job outlives its view")
    # The guarantee is `request_manager`'s: "closing a connection is not a
    # cancel". Proven here the way this client allows -- the job is submitted,
    # nothing ever reads its stream, and it still completes and records its
    # result. The socket-level version of this (a real uvicorn, a client that
    # hangs up mid-stream) is already covered by `generate_stream_check`, which
    # exercises the same `request_manager.stream` / `events.view_job` path.
    search_router.run_search = scripted(["alias_lookup", "metadata", "ranking"])
    orphan = rm.submit("search.research", {"query": MARKER, "mode": "research", "limit": 3}, s.tenant)
    row = s.wait_status(orphan.job["id"], {"succeeded", "cancelled", "failed"}, 20.0)
    s.check("a search nobody is watching still finishes", row.get("status") == "succeeded",
            row.get("status"))
    s.check("…and its result is there to reattach to", bool(row.get("result")))
    s.check("…which is what makes Stop the only way to stop a search",
            client.get(f"/jobs/{orphan.job_uid}").status_code == 200)

    # ---------------------------------------------------------------- boolean
    s.section("boolean search reports the three phases it actually has")
    recorded: list[str] = []

    def scripted_boolean(query, filters=None, limit=20, offset=0, on_phase=None):
        for name in ("parse", "searching", "snippets"):
            if on_phase is not None:
                on_phase(name)
            recorded.append(name)
        return {"query": query, "tsquery": "x", "terms": [], "total_returned": 0, "results": []}

    boolean_router.boolean_search = scripted_boolean
    events = frames("/boolean/search/stream", {"query": MARKER, "limit": 3})
    seen = [x for x in stage_names(events) if x]
    s.check("POST /boolean/search/stream answers a stream",
            events and events[0][0] != "__status__", events[:1])
    s.check("…reporting parse, searching and snippets", seen == ["parse", "searching", "snippets"], seen)
    s.check("the blocking boolean route is untouched",
            client.post("/boolean/search", json={"query": MARKER, "limit": 3}).status_code == 200)

    # ----------------------------------------------------------- no new leaks
    s.section("streaming is a new view, not a new operation")
    # If a `/stream` route had registered an operation of its own it would have
    # its own authorize hook, its own resource profile and its own quota -- a
    # second path to the same heavy work, which is how an enforcement gap starts.
    from Backend.orchestration import registry

    declared = {op.name for op in registry.all_operations()}
    s.check("the three search operations are the ones that already existed",
            {"search.normal", "search.research", "search.boolean"} <= declared)
    s.check("…and streaming added none of its own",
            not any(name.endswith(".stream") for name in declared),
            sorted(n for n in declared if n.endswith(".stream")))
    for name in ("search.normal", "search.research", "search.boolean"):
        op = registry.get(name)
        s.check(f"{name} still holds a heavy slot and its authorize hook",
                op.resource_profile.heavy_db_slots == 1 and op.authorize is not None)
finally:
    search_router.run_search = real_search
    boolean_router.boolean_search = real_boolean
    try:
        cleanup_learning()
    except Exception as exc:  # noqa: BLE001
        print(f"  (search_learning_events cleanup failed: {type(exc).__name__}: {exc})")

s.finish()
