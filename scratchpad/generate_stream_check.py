"""Streaming draft generation checks.

The point of `POST /drafting/generate/stream` is that a two-to-four-minute
generation types itself into the studio instead of the page sitting empty and
then filling at once. That makes two things matter here:

* **Tokens arrive incrementally.** A stream that buffers and emits once is
  indistinguishable from the endpoint it replaces, and the typing never happens.
* **The artifact is created exactly once, after the whole buffer arrives.** An
  explicit Stop must leave **no orphan row** — half a pleading saved under a real
  uid is worse than no pleading at all.
* **A dropped connection is not a Stop** (request orchestration v3). The stream
  is a view of a durable job: navigating away lets the draft finish and be saved
  once, and a returning studio reattaches to it.

Plus two failure modes the blocking endpoint never had to think about: an empty
stream, and `llm/adapter._stream_text` reporting a mid-stream provider failure by
yielding `[generation interrupted: …]` INTO the token stream, which must never be
typed into the canvas or saved as a paragraph of a legal document.

The model is replaced by a scripted generator, so timing is controllable and no
generation is paid for. Needs the database; self-cleaning.

    python Backend/scratchpad/generate_stream_check.py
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
from Backend.drafting import content as _C  # noqa: E402
from Backend.drafting import drafting_router  # noqa: E402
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


TITLE = "Generate stream check"

DRAFT_MD = """## COURT & CASE HEADER

IN THE COURT OF SESSIONS AT PUNE

RAM PRASAD SHARMA ...PETITIONER

## APPLICANT DETAILS

1. The applicant resides at [ADDRESS] and is aged 34 years. FIR No. 123/2026 was
registered at Shivajinagar Police Station on 15/01/2026.

## GROUNDS FOR BAIL

2. The applicant has no criminal antecedents and has deep roots in the community.

## PRAYER

3. It is prayed that the applicant be released on bail under Section 483 BNSS 2023.
"""

# ⚠️ The fixture is CANONICAL HTML, because that is what the column holds.
# `create_artifact` and `update_artifact` normalise everything they are given,
# so a markdown fixture would never equal what came back and every
# "the draft is untouched" assertion would fail against a working product.
DRAFT = _C.markdown_to_html(DRAFT_MD)


REQUEST = {
    "draft_type": "bail_regular",
    "title": TITLE,
    "instructions": "Prepare a regular bail application.",
    "use_evidence": False,
    "court": "Sessions Court, Pune",
    "party_name": "Ram Prasad Sharma",
    "opposite_party": "State of Maharashtra",
}

init_pool()
client = TestClient(app)


def created_rows() -> list[dict]:
    return fetch_all("SELECT artifact_uid::text AS u FROM workspace_artifacts WHERE title = %s", [TITLE])


def cleanup() -> int:
    """Remove the artifacts AND the notifications they produced.

    `create_artifact` fires a notification producer, so a suite that deletes
    only its artifacts still grows the notifications table every run. That is
    how `account_check`'s count assertion ended up failing against a table it
    had quietly helped fill.
    """
    rows = created_rows()
    if rows:
        execute(
            "DELETE FROM notifications WHERE entity_type = 'workspace_artifact' AND entity_uid = ANY(%s)",
            [[r["u"] for r in rows]],
        )
        execute("DELETE FROM workspace_artifacts WHERE title = %s", [TITLE])
    return len(rows)


def scripted(text: str, *, delay: float = 0.0, chunk: int = 60):
    """Stand in for the model, chunked so cancellation has somewhere to land."""
    chunks = [text[i:i + chunk] for i in range(0, len(text), chunk)]

    def _gen(prompt: str, **kw):  # noqa: ANN001
        for piece in chunks:
            if delay:
                time.sleep(delay)
            yield piece

    return _gen


def read_events(*, stop_after: int | None = None, body: dict | None = None):
    events: list[tuple[str, dict]] = []
    name: str | None = None
    with client.stream("POST", "/drafting/generate/stream", json=body or REQUEST) as response:
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: ") and name:
                events.append((name, json.loads(line[6:])))
                if stop_after is not None and len(events) >= stop_after:
                    response.close()
                    break
    return events


def only(events, name: str) -> dict | None:
    return next((d for n, d in events if n == name), None)


def stages(events) -> list[str]:
    return [d["stage"] for n, d in events if n == "stage"]


class LiveServer:
    """A real uvicorn on a loopback port, in this process.

    `TestClient` runs the app in a portal thread and `close()` only stops the
    client reading — the generator finishes and creates the artifact anyway. So
    the cancellation cases below would pass vacuously through it and prove
    nothing about the deployment path. In-process because the scripted model is
    a module attribute a subprocess would not see.
    """

    def __init__(self, port: int = 8098):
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

    def abort_after(self, *, want_tokens: int, cancel: bool = False) -> dict:
        """Read until `want_tokens` tokens, then drop the connection — or, with
        `cancel`, press Stop (`POST /jobs/{id}/cancel`) and read on to the end."""
        import httpx

        seen = {"tokens": 0, "done": False, "job_id": None, "error": None}
        name: str | None = None
        try:
            with httpx.Client(timeout=30.0) as http:
                with http.stream("POST", f"http://127.0.0.1:{self.port}/drafting/generate/stream",
                                 json=REQUEST) as response:
                    for line in response.iter_lines():
                        if line.startswith("event: "):
                            name = line[7:].strip()
                        elif line.startswith("data: "):
                            data = json.loads(line[6:])
                            if name == "stage" and data.get("job_id"):
                                seen["job_id"] = data["job_id"]
                            if name == "token":
                                seen["tokens"] += 1
                            if name == "done":
                                seen["done"] = True
                            if name == "error":
                                seen["error"] = data
                            if seen["tokens"] >= want_tokens and not seen.get("stopped"):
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


def wait_for(predicate, timeout_s: float):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    return predicate()


real_stream = drafting_router.stream_llm_completion
real_blocking = drafting_router.generate_llm_completion

try:
    cleanup()

    print("\n[1] Tokens arrive incrementally, spread over time")
    drafting_router.stream_llm_completion = scripted(DRAFT, delay=0.03)
    started = time.time()
    events = read_events()
    elapsed = time.time() - started

    tokens = [d for n, d in events if n == "token"]
    check("more than one token event", len(tokens) > 1, f"{len(tokens)} tokens")
    check("they reassemble into the draft", "".join(t["content"] for t in tokens) == DRAFT)
    check("and they were spread over time, not emitted at once", elapsed > 0.15, f"{elapsed:.2f}s")
    check("stages are the declared vocabulary",
          set(stages(events)) <= {"preparing", "generating", "validating", "saving"},
          str(stages(events)))
    check("preparing comes first", stages(events)[0] == "preparing")

    print("\n[2] `done` carries everything the non-streaming endpoint returns")
    done = only(events, "done")
    check("a done event closes the stream", done is not None)
    check("with a real artifact_uid", bool(done["artifact"]["artifact_uid"]))
    # The model emits markdown; the artifact must not. Converting at the
    # generation boundary is what stops `**bold**` arriving in a WYSIWYG editor
    # as punctuation, so this asserts the conversion rather than the raw output.
    check("the artifact holds canonical HTML, not the model's markdown",
          done["artifact"]["content"].lstrip().startswith("<"),
          done["artifact"]["content"][:40])
    check("and no markdown syntax survived into it",
          "**" not in done["artifact"]["content"] and "## " not in done["artifact"]["content"])
    for key in ("verification_note", "statutory_validation", "format_match",
                "validation", "template_match", "taxonomy", "legal_regime"):
        check(f"done carries {key}", key in done and done[key] is not None)
    check("the template resolved exactly",
          done["template_match"]["method"] == "exact", done["template_match"]["method"])
    check("the post-generation checks really ran",
          bool(done["statutory_validation"]["findings"]),
          str(len(done["statutory_validation"]["findings"])) + " findings")

    print("\n[3] The artifact is created exactly once")
    rows = created_rows()
    check("exactly one row exists", len(rows) == 1, f"{len(rows)} rows")
    stored = artifacts.get_artifact(rows[0]["u"])
    check("it holds the full draft", stored["content"] == DRAFT.strip())
    check("and the generation record", bool((stored.get("content_json") or {}).get("template_key")))
    cleanup()

    print("\n[4] One LLM run — the blocking call is never made")

    def _must_not_run(prompt: str, **kw):  # noqa: ANN001
        raise AssertionError("generate_llm_completion was called by the streaming endpoint")

    drafting_router.generate_llm_completion = _must_not_run
    drafting_router.stream_llm_completion = scripted(DRAFT)
    done = only(read_events(), "done")
    check("the stream completed without double-billing", done is not None)
    drafting_router.generate_llm_completion = real_blocking
    cleanup()

    print("\n[5] An empty stream creates nothing")
    drafting_router.stream_llm_completion = scripted("")
    events = read_events()
    error = only(events, "error")
    check("an error event is emitted", error is not None)
    check("named for the empty output", error and error.get("code") == "empty_draft", str(error))
    check("no done event follows", only(events, "done") is None)
    check("and no artifact row was created", not created_rows())

    print("\n[6] A mid-stream provider failure never reaches the document")
    # `_stream_text` reports this INTO the stream rather than raising, so a
    # caller that is already printing sees it. Passed through, it would be typed
    # into the canvas and saved as a paragraph of a pleading.
    def _interrupts(prompt: str, **kw):  # noqa: ANN001
        yield "## COURT & CASE HEADER\n\nIN THE COURT OF SESSIONS AT PUNE\n\n"
        yield "\n\n[generation interrupted: connection reset]"

    drafting_router.stream_llm_completion = _interrupts
    events = read_events()
    error = only(events, "error")
    check("it is reported as an error", error is not None and error["code"] == "generation_interrupted",
          str(error))
    check("no done event follows", only(events, "done") is None)
    check("no artifact row was created", not created_rows())
    check("the marker was never sent as a token",
          not any("[generation interrupted" in d.get("content", "")
                  for n, d in events if n == "token"))

    print("\n[7] An unknown draft_type is refused before anything streams")
    res = client.post("/drafting/generate/stream",
                      json={**REQUEST, "draft_type": "zzz_not_a_real_document"})
    check("it 400s rather than opening a stream", res.status_code == 400, str(res.status_code))
    check("and no artifact row was created", not created_rows())

    print("\n[8] Stop mid-stream creates NOTHING")
    live = LiveServer()
    try:
        drafting_router.stream_llm_completion = scripted(DRAFT, delay=0.08)
        seen = live.abort_after(want_tokens=2, cancel=True)
        check("tokens had begun to arrive", seen["tokens"] >= 1, f"{seen['tokens']} tokens")
        check("the first stage frame carried the job id", bool(seen["job_id"]))
        check("the stream ends with a cancelled error, not done",
              not seen["done"] and (seen["error"] or {}).get("code") == "cancelled", str(seen["error"]))
        time.sleep(0.5)
        check("no artifact row exists", not created_rows(), str(len(created_rows())))

        print("\n[9] A dropped connection is NOT a Stop: the draft still finishes, once")
        drafting_router.stream_llm_completion = scripted(DRAFT, delay=0.02)
        seen = live.abort_after(want_tokens=2)
        check("the client hung up before the end", not seen["done"])
        rows = wait_for(lambda: created_rows(), 20)
        check("the job ran on and created exactly one artifact", len(rows or []) == 1, str(len(rows or [])))
        check("holding the full draft", bool(rows) and artifacts.get_artifact(rows[0]["u"])["content"] == DRAFT.strip())
        import httpx

        replay = httpx.get(f"http://127.0.0.1:{live.port}/jobs/{seen['job_id']}/events", timeout=10).text
        check("reattaching to the job replays it to done", "event: done" in replay)
        cleanup()

        drafting_router.stream_llm_completion = scripted(DRAFT, delay=0.02)
        seen = live.abort_after(want_tokens=0)
        rows = wait_for(lambda: created_rows(), 20)
        check("disconnecting before the first token is not a Stop either", len(rows or []) == 1)
        cleanup()
    finally:
        live.stop()

    print("\n[10] The non-streaming endpoint is untouched")
    drafting_router.generate_llm_completion = lambda prompt, **kw: DRAFT  # noqa: E731
    res = client.post("/drafting/generate", json=REQUEST)
    check("POST /drafting/generate still answers 200", res.status_code == 200, res.text[:80])
    body = res.json()
    check("with the same response shape",
          all(k in body for k in ("artifact", "verification_note", "statutory_validation",
                                  "format_match", "validation", "template_match")))
    check("and it still creates its artifact", len(created_rows()) == 1)
finally:
    drafting_router.stream_llm_completion = real_stream
    drafting_router.generate_llm_completion = real_blocking
    removed = cleanup()
    print(f"\n  cleaned up {removed} draft(s)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
