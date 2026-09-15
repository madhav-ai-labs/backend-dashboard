"""Streaming refinement checks — with one assertion that matters most.

**Partial streamed output must never reach the draft.** Tokens are progress,
not content: they accumulate in memory, the finished text is measured, and only
then is the artifact written. A lawyer who cancels a refinement half way, or
whose connection drops, must find their document exactly as they left it — not
half-rewritten by a model that was interrupted mid-sentence.

Every abort case below therefore asserts the same two things: the content is
byte-identical, and no version was appended.

The model is replaced by a scripted generator, so timing is controllable and no
generation is paid for. Needs the database; self-cleaning.

    python Backend/scratchpad/refine_stream_check.py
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
from Backend.db import execute, init_pool  # noqa: E402
from Backend.drafting import content as _C  # noqa: E402
from Backend.drafting import drafting_router, refine as rf, statutory  # noqa: E402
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


DRAFT_MD = """## COURT & CASE HEADER

IN THE COURT OF SESSIONS AT PUNE

## APPLICANT DETAILS

1. The applicant resides at [ADDRESS] and is aged 34 years.

## PRAYER

2. It is prayed that the applicant be released on bail under Section 483 BNSS 2023.
"""

# ⚠️ The fixture is CANONICAL HTML, because that is what the column holds.
# `create_artifact` and `update_artifact` normalise everything they are given,
# so a markdown fixture would never equal what came back and every
# "the draft is untouched" assertion would fail against a working product.
DRAFT = _C.markdown_to_html(DRAFT_MD)


REFINED = DRAFT.replace("aged 34 years", "aged 34 years and is a resident of this district")

init_pool()
client = TestClient(app)
created: list[str] = []


def new_draft() -> str:
    art = artifacts.create_artifact(
        "Refine stream check", DRAFT, "bail_regular", None, None,
        {"template_key": "bail_regular", "legal_regime": statutory.CURRENT,
         "court": "Sessions Court, Pune"},
        {},
    )
    created.append(art["artifact_uid"])
    return art["artifact_uid"]


def scripted(text: str, *, delay: float = 0.0, fail_after: int | None = None):
    """A stand-in token stream, chunked so cancellation has somewhere to land."""
    chunks = [text[i:i + 40] for i in range(0, len(text), 40)]

    def _gen(prompt: str, **kw):  # noqa: ANN001
        for i, chunk in enumerate(chunks):
            if fail_after is not None and i >= fail_after:
                raise RuntimeError("ollama dropped the connection")
            if delay:
                time.sleep(delay)
            yield chunk

    return _gen


def read_events(uid: str, instruction: str, *, stop_after: int | None = None) -> list[tuple[str, dict]]:
    """Consume the SSE stream, optionally hanging up early to simulate a cancel."""
    events: list[tuple[str, dict]] = []
    name: str | None = None
    with client.stream("POST", "/drafting/refine/stream",
                       json={"artifact_uid": uid, "instruction": instruction}) as response:
        for line in response.iter_lines():
            if line.startswith("event: "):
                name = line[7:].strip()
            elif line.startswith("data: ") and name:
                events.append((name, json.loads(line[6:])))
                if stop_after is not None and len(events) >= stop_after:
                    response.close()
                    break
    return events


def stages(events) -> list[str]:
    return [d["stage"] for n, d in events if n == "stage"]


def only(events, name: str) -> dict | None:
    return next((d for n, d in events if n == name), None)


class LiveServer:
    """A real uvicorn on a loopback port, in this process.

    In-process on purpose: the scripted model is a module attribute, so a
    subprocess would not see it and the suite would need Ollama.
    """

    def __init__(self, port: int = 8099):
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

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)


def start_live_server() -> LiveServer:
    return LiveServer()


def abort_after(live: LiveServer, uid: str, instruction: str, *, want_tokens: int, cancel: bool = False) -> dict:
    """Stream until `want_tokens` have arrived, then drop the connection — or,
    with `cancel`, press Stop (`POST /jobs/{id}/cancel`) and read on to the end."""
    import httpx

    seen = {"tokens": 0, "done": False, "job_id": None, "error": None}
    name: str | None = None
    try:
        with httpx.Client(timeout=30.0) as http:
            with http.stream("POST", f"{live.base}/drafting/refine/stream",
                             json={"artifact_uid": uid, "instruction": instruction}) as response:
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
                                http.post(f"{live.base}/jobs/{seen['job_id']}/cancel")
                                seen["stopped"] = True
                                continue
                            if not cancel:
                                # Hard close: this is the disconnect under test.
                                response.close()
                                break
    except Exception:
        # A torn-down read is the expected outcome here, not a failure.
        pass
    return seen


real_stream = drafting_router.stream_llm_completion
real_gen = drafting_router.generate_llm_completion

try:
    print("\n[1] A successful streaming refine")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted(REFINED)
    events = read_events(uid, "Add that the applicant is a local resident")

    check("stages arrive before content", stages(events)[:2] == ["connecting", "reading"],
          str(stages(events)[:2]))
    check("every declared stage is one the panel knows",
          set(stages(events)) <= {"connecting", "reading", "locating", "applying",
                                  "validating", "committing"},
          str(sorted(set(stages(events)))))
    tokens = [d for n, d in events if n == "token"]
    check("content is streamed as tokens", len(tokens) > 1, f"{len(tokens)} tokens")
    check("the tokens reassemble into the refinement",
          "".join(t["content"] for t in tokens) == REFINED)

    done = only(events, "done")
    check("a done event closes the stream", done is not None)
    check("it carries the authoritative status", done["status"] == rf.CHANGED, str(done["status"]))
    check("with the real change summary", "revised 1 paragraph" in done["summary"].lower(),
          done["summary"])
    check("and the affected section", done["affected_sections"] == ["APPLICANT DETAILS"],
          str(done["affected_sections"]))
    check("and a restore point", bool(done["version_id"]))
    check("the summary is never a fabricated confirmation",
          "i've updated" not in done["summary"].lower())

    print("\n[2] The commit happens, once, after the stream")
    stored = artifacts.get_artifact(uid)
    # Compared stripped: the commit trims trailing whitespace, which is right --
    # a draft should not differ from itself by a newline the model happened to
    # emit.
    check("the draft now holds the refined text", stored["content"] == REFINED.strip())
    versions = (stored.get("metadata") or {}).get("versions") or []
    check("exactly one version was appended", len(versions) == 1, f"{len(versions)} versions")
    check("and it is a restore point, not churn", versions[0]["origin"] == "refine")
    check("the restore point holds the PRE-refine text", versions[0]["content"] == DRAFT)

    print("\n[3] A no-change refinement writes nothing")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted(DRAFT)
    events = read_events(uid, "Improve the flow")
    done = only(events, "done")
    check("status is no_change", done["status"] == rf.NO_CHANGE, str(done["status"]))
    check("the message says so", done["summary"].startswith("No changes made"), done["summary"])
    check("no restore point was manufactured", done["version_id"] is None)
    stored = artifacts.get_artifact(uid)
    check("the draft is untouched", stored["content"] == DRAFT)
    check("and no version was appended",
          not ((stored.get("metadata") or {}).get("versions") or []))

    print("\n[4] A backend error is reported, and commits nothing")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted(REFINED, fail_after=1)
    events = read_events(uid, "Add that the applicant is a local resident")
    error = only(events, "error")
    check("an error event is emitted", error is not None)
    check("it names the failure", bool(error and error.get("message")), str(error))
    check("no done event follows it", only(events, "done") is None)
    stored = artifacts.get_artifact(uid)
    check("the draft is untouched after an error", stored["content"] == DRAFT)
    check("no version was appended", not ((stored.get("metadata") or {}).get("versions") or []))

    print("\n[5] An empty stream is a no-op, not a wiped draft")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted("")
    events = read_events(uid, "Do something")
    check("it reports rather than committing nothing over the draft",
          only(events, "error") is not None or only(events, "done")["status"] == rf.NO_CHANGE)
    check("the draft survived", artifacts.get_artifact(uid)["content"] == DRAFT)

    # ── Cancellation needs a real socket ────────────────────────────────
    #
    # These run against a real uvicorn on a loopback port, in this same process
    # (so the scripted model is still in effect): `TestClient` cannot model a
    # peer going away.
    print("\n[6] Stop mid-stream persists NOTHING")
    live = start_live_server()
    try:
        uid = new_draft()
        drafting_router.stream_llm_completion = scripted(REFINED, delay=0.05)
        seen = abort_after(live, uid, "Add that the applicant is a local resident", want_tokens=2, cancel=True)
        check("tokens had begun to arrive", seen["tokens"] >= 1, f"{seen['tokens']} tokens")
        check("the stream ends with a cancelled error, not done",
              not seen["done"] and (seen["error"] or {}).get("code") == "cancelled", str(seen["error"]))
        time.sleep(0.5)
        stored = artifacts.get_artifact(uid)
        check("the draft is byte-identical to before the refinement", stored["content"] == DRAFT)
        check("no partial revision was saved", not ((stored.get("metadata") or {}).get("versions") or []))
        check("and no half-written sentence leaked in", "resident of this district" not in stored["content"])

        print("\n[7] A dropped connection is NOT a Stop: the refinement still lands, once")
        uid = new_draft()
        drafting_router.stream_llm_completion = scripted(REFINED, delay=0.02)
        seen = abort_after(live, uid, "Add that the applicant is a local resident", want_tokens=1)
        check("the client hung up before the end", not seen["done"])
        deadline = time.monotonic() + 20
        stored = artifacts.get_artifact(uid)
        while stored["content"] == DRAFT and time.monotonic() < deadline:
            time.sleep(0.2)
            stored = artifacts.get_artifact(uid)
        check("the job ran on and committed the refinement", stored["content"] != DRAFT)
        versions = [v for v in ((stored.get("metadata") or {}).get("versions") or []) if v.get("origin") == "refine"]
        check("exactly one restore point was recorded", len(versions) == 1, str(len(versions)))

        print("\n[7b] A refinement never overwrites an edit made while it ran")
        uid = new_draft()
        drafting_router.stream_llm_completion = scripted(REFINED, delay=0.08)
        edited = DRAFT + "\n\nThe lawyer's own later paragraph."
        import threading

        def edit_midway():
            time.sleep(0.6)
            artifacts.update_artifact(uid, content=edited)

        editor = threading.Thread(target=edit_midway)
        editor.start()
        seen = abort_after(live, uid, "Add that the applicant is a local resident", want_tokens=10_000)
        editor.join()
        stored = artifacts.get_artifact(uid)
        check("the stream reports the draft changed, not done",
              not seen["done"] and (seen["error"] or {}).get("code") == "stale_input", str(seen["error"]))
        check("the lawyer's edit is what the draft holds", "later paragraph" in stored["content"]
              and "resident of this district" not in stored["content"])
    finally:
        live.stop()

    print("\n[8] The deterministic path streams too, without a model")
    uid = new_draft()

    def _must_not_run(prompt: str, **kw):  # noqa: ANN001
        raise AssertionError("the model was called for a deterministic edit")
        yield  # pragma: no cover

    drafting_router.stream_llm_completion = _must_not_run
    events = read_events(uid, "Change the address to 4 MG Road")
    done = only(events, "done")
    check("it completes", done is not None and done["status"] == rf.CHANGED)
    check("with no token events, because there was nothing to generate",
          not any(n == "token" for n, _ in events))
    check("the substitution landed", "4 MG Road" in artifacts.get_artifact(uid)["content"])
    check("and it says it was a direct substitution",
          "direct substitution" in done["summary"], done["summary"])

    print("\n[9] Drift and statutory findings ride the final event")
    uid = new_draft()
    drafting_router.stream_llm_completion = scripted(
        DRAFT.replace("Section 483 BNSS 2023", "Section 482 BNSS 2023")
    )
    events = read_events(uid, "Tighten paragraph 2")
    done = only(events, "done")
    check("the stream carries the drift assessment", done.get("drift") is not None)
    check("substantive drift is reported",
          "statutory provisions" in [s["label"] for s in done["drift"]["substantive"]],
          str(done["drift"]["substantive"]))
    check("statutory validation ran on the streamed result",
          bool((done.get("statutory_validation") or {}).get("findings")))
    check("the draft text was not corrected",
          "Section 482 BNSS 2023" in artifacts.get_artifact(uid)["content"])

    print("\n[10] Malformed requests are refused before anything streams")
    check("an unknown artifact 404s",
          client.post("/drafting/refine/stream",
                      json={"artifact_uid": "00000000-0000-0000-0000-000000000000",
                            "instruction": "x"}).status_code == 404)
    uid = new_draft()
    check("an empty instruction is a 400",
          client.post("/drafting/refine/stream",
                      json={"artifact_uid": uid, "instruction": "   "}).status_code == 400)
finally:
    drafting_router.stream_llm_completion = real_stream
    drafting_router.generate_llm_completion = real_gen
    for uid in created:
        execute("DELETE FROM workspace_artifacts WHERE artifact_uid = %s", [uid])
    print(f"\n  cleaned up {len(created)} draft(s)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
