"""Refinement checks: what was asked, what changed, and what the panel is told.

The assertion this suite exists for is a negative one. `POST /drafting/refine`
used to return the rewritten document and nothing else, and the Insights panel
answered every success with "Done — I've updated the draft" whether or not a
single character had moved. **No path here may report a change without a
measured change to point at.**

Around that sit the drift rules: an instruction that names a field, paragraph or
section is held to it, an instruction that names nothing is broad by definition
and is never flagged for breadth, and legal substance — provisions, citations,
dates, amounts, party names, FIR particulars — is watched separately and harder,
because those must never move as a side effect of an editing operation.

The model is replaced by a canned function, so every assertion is deterministic
and the suite costs no generation. Needs the database; self-cleaning.

    python Backend/scratchpad/refine_check.py
"""
from __future__ import annotations

import sys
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

RAM PRASAD SHARMA ...PETITIONER

## APPLICANT DETAILS

1. The applicant resides at [ADDRESS] and is aged 34 years. FIR No. 123/2026 was
registered at Shivajinagar Police Station on 15/01/2026.

## GROUNDS FOR BAIL

2. The applicant has no criminal antecedents and the sum of Rs 8,00,000 said to
have been misappropriated is disputed in its entirety.

## PRAYER

3. It is prayed that the applicant be released on bail under Section 483 BNSS 2023.
"""

# ⚠️ The fixture is CANONICAL HTML, because that is what the column holds.
# `create_artifact` and `update_artifact` normalise everything they are given,
# so a markdown fixture would never equal what came back and every
# "the draft is untouched" assertion would fail against a working product.
DRAFT = _C.markdown_to_html(DRAFT_MD)


init_pool()
client = TestClient(app)
created: list[str] = []


def new_draft(content: str = DRAFT) -> str:
    art = artifacts.create_artifact(
        "Refine check draft", content, "bail_regular", None, None,
        {"template_key": "bail_regular", "legal_regime": statutory.CURRENT,
         "court": "Sessions Court, Pune"},
        {},
    )
    created.append(art["artifact_uid"])
    return art["artifact_uid"]


def canned(text: str):
    """Stand in for the model, so the assertion is about our code, not Ollama."""
    def _fake(prompt: str, **kw):  # noqa: ANN001
        return text
    return _fake


def refine(uid: str, instruction: str) -> dict:
    res = client.post("/drafting/refine",
                      json={"artifact_uid": uid, "instruction": instruction})
    return res.json() if res.status_code == 200 else {"_status_code": res.status_code, **res.json()}


real_llm = drafting_router.generate_llm_completion

try:
    print("\n[1] Scope is decided by what the instruction names")
    for instruction, expected in [
        ("[ADDRESS] - 4 MG Road", rf.FIELD),
        ("Change the address to 4 MG Road", rf.FIELD),
        ('replace "Shivajinagar" with "Deccan"', rf.PHRASE),
        ("Tighten paragraph 2", rf.PARAGRAPH),
        ("Make the prayer stronger", rf.SECTION),
        ("Rewrite the whole petition to be more concise", rf.DOCUMENT),
        ("Make it shorter", rf.DOCUMENT),
    ]:
        scope = rf.intended_scope(instruction, "bail_regular", DRAFT)
        check(f"{instruction[:42]!r}", scope.kind == expected, f"{scope.kind} (wanted {expected})")
    check("an instruction naming nothing is broad, so breadth is intended",
          rf.intended_scope("Make it shorter", "bail_regular", DRAFT).is_broad)

    print("\n[2] The deterministic path runs with no model at all")
    drafting_router.generate_llm_completion = canned("MODEL SHOULD NOT HAVE RUN")
    uid = new_draft()
    body = refine(uid, "Change the address to 4 MG Road")
    check("a field substitution succeeds", body.get("status") == rf.CHANGED, str(body.get("status")))
    check("and it did NOT call the model",
          "MODEL SHOULD NOT HAVE RUN" not in (body["artifact"]["content"] or ""))
    check("the placeholder is gone", "[ADDRESS]" not in body["artifact"]["content"])
    check("the value is in", "4 MG Road" in body["artifact"]["content"])
    check("exactly one paragraph changed", len(body["changes"]) == 1, str(len(body["changes"])))
    check("the summary says it was a direct substitution",
          "direct substitution" in body["summary"], body["summary"])
    check("nothing drifted", body["drift"]["in_scope"] is True)
    check("a restore point came back", bool(body.get("version_id")))

    print("\n[3] A no-op is reported as a no-op, and writes nothing")
    uid = new_draft()
    before = artifacts.get_artifact(uid)
    drafting_router.generate_llm_completion = canned(DRAFT)  # model returns it unchanged
    body = refine(uid, "Improve the flow of the argument")
    check("status is no_change", body.get("status") == rf.NO_CHANGE, str(body.get("status")))
    check("no changes are listed", body["changes"] == [])
    check("no restore point was manufactured", body.get("version_id") is None)
    check("the summary says so plainly",
          body["summary"].startswith("No changes made"), body["summary"])
    check("the summary never claims an update",
          "updated the draft" not in body["summary"].lower() and "done" not in body["summary"].lower())
    after = artifacts.get_artifact(uid)
    check("the artifact was not written to", after["content"] == before["content"])
    check("and no version was appended",
          len((after.get("metadata") or {}).get("versions") or []) ==
          len((before.get("metadata") or {}).get("versions") or []))

    print("\n[4] Whitespace alone is not a change")
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(DRAFT.replace("\n\n", "\n\n\n"))
    check("a reflow reports no_change", refine(uid, "Tidy the spacing")["status"] == rf.NO_CHANGE)

    print("\n[5] A failed refinement leaves the draft alone")
    uid = new_draft()

    def _boom(prompt: str, **kw):  # noqa: ANN001
        raise RuntimeError("ollama exploded")

    drafting_router.generate_llm_completion = _boom
    res = client.post("/drafting/refine", json={"artifact_uid": uid, "instruction": "Do something"})
    check("the endpoint reports the failure", res.status_code == 502, str(res.status_code))
    check("and the draft is untouched", artifacts.get_artifact(uid)["content"] == DRAFT)

    drafting_router.generate_llm_completion = canned("")
    res = client.post("/drafting/refine", json={"artifact_uid": uid, "instruction": "Do something"})
    check("an empty model response is a no_change, not a wiped draft",
          res.json().get("status") == rf.NO_CHANGE)
    check("the draft survived the empty response",
          artifacts.get_artifact(uid)["content"] == DRAFT)

    print("\n[6] Multiple changed sections are named")
    uid = new_draft()
    two_sections = DRAFT.replace("no criminal antecedents", "no antecedents whatsoever").replace(
        "It is prayed that", "It is most respectfully prayed that")
    drafting_router.generate_llm_completion = canned(two_sections)
    body = refine(uid, "Rewrite the whole petition in a more formal register")
    check("both changed paragraphs are reported", len(body["changes"]) == 2, str(len(body["changes"])))
    check("and both sections are named",
          set(body["affected_sections"]) == {"GROUNDS FOR BAIL", "PRAYER"},
          str(body["affected_sections"]))
    check("the summary names them", "GROUNDS FOR BAIL" in body["summary"], body["summary"])
    check("a broad instruction is not flagged for breadth",
          body["drift"]["in_scope"] is True and body["drift"]["note"] is None)

    print("\n[7] An out-of-scope edit is flagged")
    # Deliberately NOT a deterministic instruction. The fast path applies an
    # exact substitution and cannot drift, so drift has to be exercised on the
    # model path — "Tighten paragraph 2" is paragraph-scoped and has no rule.
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(
        DRAFT.replace("in its entirety", "entirely")
             .replace("It is prayed that", "It is most respectfully prayed that")
    )
    body = refine(uid, "Tighten paragraph 2")
    check("the edit is still applied", body["status"] == rf.CHANGED)
    check("but the drift is reported", body["drift"]["in_scope"] is False)
    check("with a count of what strayed", body["drift"]["out_of_scope_paragraphs"] >= 1,
          str(body["drift"]["out_of_scope_paragraphs"]))
    check("and the summary carries the warning", "outside the part you named" in body["summary"],
          body["summary"][:90])

    print("\n[8] Legal substance that moves without being asked for is flagged harder")
    cases = [
        ("a statutory provision", "Section 483 BNSS 2023", "Section 439 CrPC", "statutory provisions"),
        ("a date", "15/01/2026", "15/02/2026", "dates"),
        ("an amount", "Rs 8,00,000", "Rs 9,00,000", "monetary amounts"),
        ("a party name", "RAM PRASAD SHARMA", "RAJESH KUMAR", "party names"),
        ("an FIR number", "123/2026", "456/2026", "FIR particulars"),
    ]
    for label, old, new, expected_label in cases:
        uid = new_draft()
        drafting_router.generate_llm_completion = canned(DRAFT.replace(old, new))
        body = refine(uid, "Tighten paragraph 2")
        labels = [s["label"] for s in body["drift"]["substantive"]]
        check(f"{label} moving unasked is caught", expected_label in labels, str(labels))

    check("the warning names it as applied, not corrected",
          "applied, not corrected automatically" in body["summary"], body["summary"][-70:])

    print("\n[9] A value the lawyer asked to change is not drift")
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(DRAFT.replace("15/01/2026", "15/02/2026"))
    body = refine(uid, "Correct the FIR date to 15/02/2026")
    check("an explicitly requested date change is not reported as drift",
          not body["drift"]["substantive"], str(body["drift"]["substantive"]))

    # …but cancelling the counterpart must not blind the check to a SECOND,
    # unnamed value moving in the same edit.
    uid = new_draft(DRAFT + "\n4. A further hearing took place on 01/03/2026.\n")
    drafting_router.generate_llm_completion = canned(
        (DRAFT + "\n4. A further hearing took place on 02/03/2026.\n")
        .replace("15/01/2026", "15/02/2026")
    )
    body = refine(uid, "Correct the FIR date to 15/02/2026")
    check("but a second, unnamed date moving in the same edit still is",
          "dates" in [s["kind"] for s in body["drift"]["substantive"]],
          str(body["drift"]["substantive"]))

    print("\n[10] A formatting instruction that moves legal substance is the hardest flag")
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(
        DRAFT.replace("Section 483 BNSS 2023", "Section 482 BNSS 2023")
    )
    body = refine(uid, "Fix the paragraph numbering")
    check("substance moving under a formatting instruction is caught",
          "statutory provisions" in [s["label"] for s in body["drift"]["substantive"]])
    check("the note leads with the substantive warning",
          body["drift"]["note"].startswith("This edit also changed legal substance"),
          body["drift"]["note"][:60])

    print("\n[11] Statutory validation is re-run after an edit")
    uid = new_draft()
    # Regular bail before a Sessions Court is expected to rest on s.483; the
    # model swapping in 482 must be caught by the same check generation runs.
    drafting_router.generate_llm_completion = canned(
        DRAFT.replace("Section 483 BNSS 2023", "Section 482 BNSS 2023")
    )
    body = refine(uid, "Rewrite the whole petition more concisely")
    validation = body.get("statutory_validation") or {}
    check("the refined draft was validated", bool(validation.get("findings")))
    check("the wrong provision is flagged",
          any(f["status"] == statutory.MISMATCH for f in validation["findings"]),
          str([f["status"] for f in validation["findings"]]))
    check("the audit is persisted on the artifact",
          bool((artifacts.get_artifact(uid).get("content_json") or {}).get("statutory_validation")))
    check("the draft text was NOT corrected",
          "Section 482 BNSS 2023" in artifacts.get_artifact(uid)["content"])

    print("\n[12] Restore points survive ordinary editing")
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(DRAFT.replace("[ADDRESS]", "4 MG Road"))
    body = refine(uid, "Rewrite the whole petition more concisely")
    restore_id = body["version_id"]
    for i in range(30):
        artifacts.update_artifact(uid, content=f"{DRAFT}\n\nautosave {i}")
    versions = (artifacts.get_artifact(uid).get("metadata") or {}).get("versions") or []
    check("the refine restore point outlived 30 autosaves",
          any(v.get("version_id") == restore_id for v in versions),
          f"{len(versions)} versions kept")
    check("the history is still capped", len(versions) <= 45, str(len(versions)))

    print("\n[13] Revert restores, and is itself undoable")
    uid = new_draft()
    drafting_router.generate_llm_completion = canned(DRAFT.replace("[ADDRESS]", "4 MG Road"))
    body = refine(uid, "Change the address to 4 MG Road")
    restore_id = body["version_id"]
    check("the refine landed", "4 MG Road" in artifacts.get_artifact(uid)["content"])

    res = client.post(f"/artifacts/{uid}/revert", json={"version_id": restore_id})
    check("revert succeeds", res.status_code == 200, res.text[:80])
    check("and the original text is back", "[ADDRESS]" in res.json()["content"])

    listed = client.get(f"/artifacts/{uid}/versions").json()["results"]
    undo_of_revert = next((v for v in listed if v["origin"] == "revert"), None)
    check("the revert itself left a restore point", undo_of_revert is not None)
    if undo_of_revert:
        again = client.post(f"/artifacts/{uid}/revert",
                            json={"version_id": undo_of_revert["version_id"]})
        check("so the revert can be undone", "4 MG Road" in again.json()["content"])

    check("an unknown version is a 404, not a silent no-op",
          client.post(f"/artifacts/{uid}/revert", json={"version_id": "nope"}).status_code == 404)

    print("\n[14] The two standing guarantees the frontend relies on")
    patched = client.patch(f"/artifacts/{uid}", json={"content": "edited", "metadata": {}})
    check("PATCH /artifacts/{uid} returns updated_at", bool(patched.json().get("updated_at")))
    check("and the artifact_uid stays non-empty", bool(patched.json().get("artifact_uid")))

    print("\n[15] Collaborators")
    body = client.get(f"/artifacts/{uid}/collaborators").json()
    check("the endpoint answers", "results" in body and "count" in body)
    check("it lists the people the authorization engine lets in, and why",
          body.get("scope") == "access" and all(p.get("via") for p in body["results"]), str(body.get("scope")))
    check("a member carries a uid and a name or email",
          not body["results"] or (body["results"][0].get("user_uid")
                                  and (body["results"][0].get("full_name")
                                       or body["results"][0].get("email"))))
    check("an unknown artifact 404s",
          client.get("/artifacts/00000000-0000-0000-0000-000000000000/collaborators").status_code == 404)

    print("\n[16] No fabricated confirmations anywhere")
    import inspect  # noqa: E402
    summary_src = inspect.getsource(rf.build_summary)
    check("build_summary contains no canned success string",
          "I've updated" not in summary_src and "Done" not in summary_src)
    check("every summary it can produce is derived from measured changes",
          rf.build_summary(rf.NO_CHANGE, [], []) != rf.build_summary(rf.CHANGED, [], []))
finally:
    drafting_router.generate_llm_completion = real_llm
    for uid in created:
        execute("DELETE FROM workspace_artifacts WHERE artifact_uid = %s", [uid])
    print(f"\n  cleaned up {len(created)} draft(s)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
