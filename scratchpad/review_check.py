"""LLM review checks — the enhancement layer, and the limits on it.

`analyzer.py` owns objective validation. This layer adds only what regex cannot
judge, under three rules the suite exists to hold it to:

1. **A suggestion must be usable.** "This clause could be more precise" is a
   complaint, not a suggestion. A finding without real replacement text is
   dropped at the parse boundary, because a card whose Apply button cannot do
   anything is worse than no card.
2. **Rules win.** A finding restating something the rules already reported is
   discarded; the LLM never re-reports a placeholder the regex found.
3. **Nothing is applied.** Findings are recommendations, persisted only when the
   review completes, and marked stale when the document has moved on.

The model is scripted, so the assertions are about our parsing and validation
rather than about Ollama, and the suite costs no generation.

    python Backend/scratchpad/review_check.py
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the jobs this suite's requests become are removed at exit

from fastapi.testclient import TestClient  # noqa: E402

from Backend.artifacts import service as artifacts  # noqa: E402
from Backend.db import execute, fetch_all, init_pool  # noqa: E402
from Backend.drafting import content as C, drafting_router, review  # noqa: E402
from Backend.drafting.analyzer import analyze_draft  # noqa: E402
from Backend.main import app  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


TITLE = "Review check draft"
WEAK = "The applicant is a good person and should get bail because he is innocent."

DRAFT = C.markdown_to_html(f"""## IN THE COURT OF SESSIONS AT PUNE

RAM PRASAD SHARMA ...PETITIONER

## GROUNDS FOR BAIL

{WEAK} FIR No. 123/2026 was registered at Shivajinagar Police Station and the
investigation has since concluded without any recovery being effected.

## PRAYER

Wherefore it is prayed that the applicant be released on bail, and that [DATE]
be fixed for compliance.
""")


def jsonl(*objects: dict) -> list[str]:
    """A scripted model response, chunked mid-line so streaming is exercised."""
    payload = "\n".join(json.dumps(o) for o in objects) + "\n"
    return [payload[i:i + 37] for i in range(0, len(payload), 37)]


def scripted(chunks: list[str]):
    def _gen(prompt: str, **kw):  # noqa: ANN001
        yield from chunks
    return _gen


GOOD_SUGGESTION = {
    "kind": "suggestion",
    "title": "Ground asserted without support",
    "body": "The submission asserts innocence without pointing to the material.",
    "section": "GROUNDS FOR BAIL",
    "original": WEAK,
    "replacement": ("It is respectfully submitted that the material collected during "
                    "investigation discloses no prima facie case against the applicant."),
    "confidence": "high",
}

init_pool()
client = TestClient(app)
created: list[str] = []


def new_draft(content: str = DRAFT) -> str:
    art = artifacts.create_artifact(
        TITLE, content, "bail_regular", None, None,
        {"template_key": "bail_regular", "court": "Sessions Court, Pune"}, {},
    )
    created.append(art["artifact_uid"])
    return art["artifact_uid"]


def cleanup() -> int:
    rows = fetch_all("SELECT artifact_uid::text AS u FROM workspace_artifacts WHERE title = %s", [TITLE])
    if rows:
        execute(
            "DELETE FROM notifications WHERE entity_type = 'workspace_artifact' AND entity_uid = ANY(%s)",
            [[r["u"] for r in rows]],
        )
        execute("DELETE FROM workspace_artifacts WHERE title = %s", [TITLE])
    return len(rows)


def read_events(uid: str, *, stop_after: int | None = None) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name: str | None = None
    with client.stream("POST", "/drafting/review/stream", json={"artifact_uid": uid}) as response:
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: ") and name:
                events.append((name, json.loads(line[6:])))
                if stop_after is not None and len(events) >= stop_after:
                    response.close()
                    break
    return events


def only(events, name: str):
    return next((d for n, d in events if n == name), None)


class PacedChunks(list):
    """A chunk list that paces itself, so a client can hang up mid-stream."""

    def __iter__(self):
        for chunk in list.__iter__(self):
            time.sleep(0.08)
            yield chunk


class LiveServer:
    """A real uvicorn on a loopback port, in this process.

    ⚠️ Cancellation cannot be tested through `TestClient`: it runs the app in a
    portal thread and `close()` only stops the client reading, so the generator
    runs to completion and persists the review anyway. In-process because the
    scripted model is a module attribute a subprocess would not see.
    """

    def __init__(self, port: int = 8097):
        import threading
        import uvicorn

        self.port = port
        self._server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        for _ in range(100):
            if self._server.started:
                return
            time.sleep(0.1)
        raise RuntimeError("live server did not start")

    def abort_after(self, uid: str, *, want_events: int, cancel: bool = False) -> dict:
        """Read `want_events` frames, then drop the connection — or, with
        `cancel`, press Stop (`POST /jobs/{id}/cancel`) and read on to the end."""
        import httpx

        seen = {"events": 0, "job_id": None, "last": None, "stopped": False}
        name = None
        try:
            with httpx.Client(timeout=30.0) as http:
                with http.stream("POST", f"http://127.0.0.1:{self.port}/drafting/review/stream",
                                 json={"artifact_uid": uid}) as response:
                    for line in response.iter_lines():
                        if line.startswith("event: "):
                            name = line[7:].strip()
                        if line.startswith("data: "):
                            data = json.loads(line[6:])
                            seen["events"] += 1
                            seen["last"] = (name, data)
                            if name == "stage" and data.get("job_id"):
                                seen["job_id"] = data["job_id"]
                            if seen["events"] >= want_events and not seen["stopped"]:
                                if cancel and seen["job_id"]:
                                    http.post(f"http://127.0.0.1:{self.port}/jobs/{seen['job_id']}/cancel")
                                    seen["stopped"] = True
                                    continue
                                if not cancel:
                                    response.close()
                                    break
        except Exception:
            pass  # a torn-down read is the expected outcome here
        return seen

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


real_stream = drafting_router.stream_llm_completion

try:
    cleanup()
    rules = analyze_draft(DRAFT, "bail_regular")

    print("\n[1] Findings parse and stream as their lines complete")
    objects = list(review.parse_jsonl(iter(jsonl(
        {"kind": "brief", "text": "A regular bail application for Ram Prasad Sharma."},
        GOOD_SUGGESTION,
    ))))
    check("both objects parse from a mid-line-chunked stream", len(objects) == 2, str(len(objects)))
    check("the brief comes first", objects[0]["kind"] == "brief")

    check("a code fence is ignored", review._parse_line("```json") is None)
    check("a numbered line still parses", review._parse_line('1. {"kind":"brief","text":"x"}') is not None)
    check("a blank line is skipped", review._parse_line("   ") is None)
    check("prose is skipped, not fatal", review._parse_line("Here are my findings:") is None)
    check("malformed JSON is skipped", review._parse_line('{"kind": "brief", ') is None)

    print("\n[2] A suggestion must carry usable replacement text")
    text = C.to_plain_text(DRAFT)
    check("a complete suggestion is accepted",
          review.to_finding(GOOD_SUGGESTION, text, set()) is not None)
    check("one with no replacement is dropped",
          review.to_finding({**GOOD_SUGGESTION, "replacement": ""}, text, set()) is None)
    check("one with no original is dropped",
          review.to_finding({**GOOD_SUGGESTION, "original": ""}, text, set()) is None)
    check("one whose replacement equals the original is dropped",
          review.to_finding({**GOOD_SUGGESTION, "replacement": WEAK}, text, set()) is None)
    check("an anchor too short to locate is dropped",
          review.to_finding({**GOOD_SUGGESTION, "original": "the"}, text, set()) is None)
    check("an anchor that is NOT in the draft is dropped -- Apply would no-op",
          review.to_finding(
              {**GOOD_SUGGESTION, "original": "A sentence the draft never contained at all."},
              text, set()) is None)

    print("\n[3] Rules win — the model never restates them")
    fingerprints = review.rule_fingerprints(rules)
    # Fingerprints are lowercased so the overlap test is case-insensitive.
    check("the rules found the placeholder", any("[date]" in str(f) for f in fingerprints),
          str(sorted(fingerprints))[:90])
    duplicate = {**GOOD_SUGGESTION,
                 "title": "Placeholder [DATE] still present",
                 "body": "The draft still contains [DATE]."}
    check("a finding duplicating a rule finding is discarded",
          review.to_finding(duplicate, text, fingerprints) is None)
    check("an unrelated finding still gets through",
          review.to_finding(GOOD_SUGGESTION, text, fingerprints) is not None)

    print("\n[4] The stream end to end")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted(jsonl(
        {"kind": "brief", "text": "A regular bail application for Ram Prasad Sharma, on the "
                                  "ground that the material discloses no prima facie case."},
        GOOD_SUGGESTION,
        {"kind": "suggestion", "title": "Vague", "body": "Could be clearer."},  # no replacement
        {**GOOD_SUGGESTION, "title": "Ground asserted without support"},  # duplicate title
    ))
    events = read_events(uid)
    brief = only(events, "brief")
    findings = [d for n, d in events if n == "finding"]
    done = only(events, "done")

    check("a brief is emitted", brief is not None and len(brief["text"]) > 20,
          (brief or {}).get("text", "")[:60])
    check("exactly one usable finding survives", len(findings) == 1, f"{len(findings)} findings")
    check("it is tagged as model-authored", findings and findings[0]["source"] == "llm")
    check("it carries a replacement the editor can apply",
          findings and findings[0]["replacement"] and findings[0]["original"])
    check("it carries a confidence", findings and findings[0]["confidence"] == "high")
    check("the stream completes", done is not None and done["status"] == "complete")

    print("\n[5] The review is persisted, and re-served on reopen")
    stored = (artifacts.get_artifact(uid).get("content_json") or {}).get("ai_review")
    check("it was written to the artifact", bool(stored))
    check("with the version it reviewed", stored["version"] == C.content_version(DRAFT))
    served = client.post("/drafting/analyze", json={"artifact_uid": uid}).json()
    check("analyze serves the brief back", served["brief"] == stored["brief"])
    check("and the AI findings", len(served["ai_insights"]) == 1)
    check("not marked stale while the text is unchanged", served["ai_review"]["stale"] is False)
    check("rule findings are still there and still authoritative",
          any(i.get("source") == "rule" for i in served["insights"]))

    print("\n[6] Editing the draft marks the review stale")
    # The party name in the fixture is uppercase; a title-case replace changed
    # nothing at all and the "stale" assertion passed against an unedited draft.
    edited = DRAFT.replace("RAM PRASAD SHARMA", "RAJESH KUMAR")
    assert edited != DRAFT, "the fixture edit must actually change the text"
    artifacts.update_artifact(uid, content=edited)
    served = client.post("/drafting/analyze", json={"artifact_uid": uid}).json()
    check("the stored review is marked stale", served["ai_review"]["stale"] is True)
    check("and every finding carries the mark",
          all(f.get("stale") for f in served["ai_insights"]))
    check("the findings are not silently dropped either", len(served["ai_insights"]) == 1)

    print("\n[7] No model, no problem — rules keep working")
    uid2 = new_draft()
    settings = drafting_router.get_settings()
    original_flag = settings.enable_llm
    try:
        object.__setattr__(settings, "enable_llm", False)
        events = read_events(uid2)
        err = only(events, "error")
        check("the review reports that it is unavailable",
              err is not None and err["code"] == "llm_disabled", str(err))
        check("it says the deterministic checks are unaffected",
              err and "unaffected" in err["message"])
        check("no done event", only(events, "done") is None)
        served = client.post("/drafting/analyze", json={"artifact_uid": uid2}).json()
        check("rule findings are still served", bool(served["insights"]))
        check("and the review status says not_run", served["ai_review"]["status"] == "not_run")
    finally:
        object.__setattr__(settings, "enable_llm", original_flag)

    print("\n[8] A stopped review persists nothing; a dropped connection is not a Stop")
    uid3 = new_draft()
    drafting_router.stream_llm_completion = scripted(PacedChunks(jsonl(
        {"kind": "brief", "text": "A brief that will never be committed."}, GOOD_SUGGESTION,
    )))
    live = LiveServer()
    try:
        seen = live.abort_after(uid3, want_events=2, cancel=True)
        time.sleep(0.5)
        stored3 = (artifacts.get_artifact(uid3).get("content_json") or {}).get("ai_review")
        check("the stream ends with a cancelled error", seen["last"] and seen["last"][0] == "error"
              and seen["last"][1].get("code") == "cancelled", str(seen["last"]))
        check("nothing was written for a stopped review", not stored3, str(stored3)[:70])

        uid4 = new_draft()
        drafting_router.stream_llm_completion = scripted(PacedChunks(jsonl(
            {"kind": "brief", "text": "A brief that still lands."}, GOOD_SUGGESTION,
        )))
        live.abort_after(uid4, want_events=2)
        deadline = time.monotonic() + 15
        stored4 = None
        while not stored4 and time.monotonic() < deadline:
            time.sleep(0.2)
            stored4 = (artifacts.get_artifact(uid4).get("content_json") or {}).get("ai_review")
        check("a review whose tab was closed still completes and is persisted",
              bool(stored4) and stored4.get("brief") == "A brief that still lands.", str(stored4)[:70])
    finally:
        live.stop()

    print("\n[9] Guards")
    check("an unknown artifact 404s",
          client.post("/drafting/review/stream",
                      json={"artifact_uid": "00000000-0000-0000-0000-000000000000"}).status_code == 404)
    empty = new_draft("<p></p>")
    check("an empty draft is a 400, not an empty review",
          client.post("/drafting/review/stream", json={"artifact_uid": empty}).status_code == 400)
    check("MAX_FINDINGS is bounded", review.MAX_FINDINGS <= 10, str(review.MAX_FINDINGS))
finally:
    drafting_router.stream_llm_completion = real_stream
    removed = cleanup()
    print(f"\n  cleaned up {removed} draft(s)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
