"""Self-healing checks — evidence-backed, policy-controlled, audited, reversible.

The properties the review brief made non-negotiable, each asserted:

  * rules first: metadata the judgment already confirms costs no model call;
  * a model's answer becomes a proposal only if its quoted words are really in the
    judgment and the value is really in the quote — confidence alone admits nothing;
  * review-only by default; with auto-apply on, identity / party / court / date
    fields are still never auto-applied, and conflicts never are;
  * approving changes what readers see and **never writes `legal_cases`**;
  * revert restores the previous value; every action leaves an immutable audit row;
  * the queue dedupes per source version, retries with backoff, reclaims dead
    leases, refunds yields, and requeues on request;
  * the worker never takes a job while user work holds or has just used the model.

Runs against one real case from the corpus. The model is faked, and so is the
evidence window where a test needs exact passages. Self-cleaning.

    python Backend/scratchpad/healing_check.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
from datetime import date
from pathlib import Path
from types import SimpleNamespace

os.environ["HEALING_WORKER_ENABLED"] = "false"

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

import httpx  # noqa: E402
import psycopg2  # noqa: E402

from Backend.db import db_cursor, execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.healing import corrections, detector, policy, queue, worker as W  # noqa: E402
from Backend.healing import fields as F  # noqa: E402
from Backend.llm.adapter import ModelYielded  # noqa: E402
from Backend.llm.scheduler import P0, P1, P2, P3, ModelGate  # noqa: E402
from Backend.research import archive, source_version  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def raises(exc_type, fn, *a, **kw) -> bool:
    try:
        fn(*a, **kw)
    except exc_type:
        return True
    except Exception:
        return False
    return False


init_pool()

# A real case with a court and a title, untouched by healing so far.
CASE = fetch_one(
    """
    SELECT c.case_uid, c.id FROM legal_cases c
    WHERE c.case_title IS NOT NULL AND c.court_name IS NOT NULL
      AND EXISTS (SELECT 1 FROM legal_paragraphs p WHERE p.case_uid = c.case_uid)
      AND NOT EXISTS (SELECT 1 FROM metadata_correction_candidates m WHERE m.case_uid = c.case_uid)
      AND NOT EXISTS (SELECT 1 FROM model_jobs j WHERE j.case_uid = c.case_uid)
      AND NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = c.case_uid)
    ORDER BY c.id LIMIT 1
    """
)
UID, CASE_ID = CASE["case_uid"], CASE["id"]
RAW = source_version.load_raw_case(UID)


def cleanup() -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        cur.execute("DELETE FROM metadata_application_log WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM metadata_correction_candidates WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM model_jobs WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM case_source_versions WHERE case_uid = %s", [UID])


def fingerprint() -> str:
    return fetch_one("SELECT md5(row_to_json(c)::text) AS h FROM legal_cases c WHERE case_uid = %s", [UID])["h"]


def resolved(field: str):
    row = fetch_one(f"SELECT resolved_{field} AS v FROM v_resolved_cases WHERE case_uid = %s", [UID])
    return None if row["v"] is None else str(row["v"])


def audit_modes(correction_uid: str) -> list[str]:
    return [r["application_mode"] for r in fetch_all(
        """
        SELECT l.application_mode FROM metadata_application_log l
        JOIN metadata_correction_candidates c ON c.id = l.correction_id
        WHERE c.correction_uid = %s ORDER BY l.id
        """,
        [correction_uid],
    )]


# --- synthetic evidence ------------------------------------------------------

GOOD_CURRENT = {
    "case_title": "Ram Kumar vs State of Bihar",
    "petitioner": "Ram Kumar",
    "respondent": "State of Bihar",
    "court_name": "Supreme Court of India",
    "judgment_date": date(2019, 3, 12),
    "case_number": "Criminal Appeal No. 123 of 2019",
}

OPENING = ("IN THE SUPREME COURT OF INDIA CRIMINAL APPELLATE JURISDICTION CRIMINAL APPEAL NO. 123 OF 2019 "
           "Ram Kumar ... Appellant Versus The State of Bihar ... Respondent")
CLOSING = "The appeal is accordingly allowed. New Delhi; March 12, 2019"


def window(*texts: str) -> list[detector.Passage]:
    out = []
    for i, t in enumerate(texts, start=1):
        out.append(detector.Passage(ref=f"E{i}", text=t, paragraph_uid=f"para-{i}", paragraph_number=i, page_number=1,
                                    position="opening" if i < len(texts) else "closing"))
    return out


class Model:
    def __init__(self, reply: str = ""):
        self.reply = reply
        self.prompts: list[str] = []
        self.raise_with: BaseException | None = None

    def __call__(self, prompt, *, style, priority, **kw):  # noqa: ANN001
        self.prompts.append(prompt)
        if self.raise_with:
            raise self.raise_with
        return self.reply


real_window = detector.evidence_window
cleanup()
before = fingerprint()

try:
    # =======================================================================
    print(f"\n[1] Rules first  (case {UID[:8]}…)")
    detector.evidence_window = lambda _uid: window(OPENING, CLOSING)
    model = Model()
    found = detector.detect(UID, GOOD_CURRENT, generate=model)
    check("metadata the judgment confirms is already_valid", found.outcome == "already_valid", found.outcome)
    check("and cost no model call", not model.prompts and not found.model_called)
    check("a cause title split across the title block still verifies",
          found.field_states["case_title"] == detector.VERIFIED, str(found.field_states))
    check("a date written 'March 12, 2019' verifies an ISO date",
          found.field_states["judgment_date"] == detector.VERIFIED)

    noisy = {**GOOD_CURRENT, "case_title": "Ram Kumar Waz vs State of Bihar", "case_number": None}
    model = Model('{"fields": []}')
    found = detector.detect(UID, noisy, generate=model)
    check("only unverified or missing fields reach the model", len(model.prompts) == 1)
    asked = model.prompts[0].split("JUDGMENT EVIDENCE")[0] if model.prompts else ""
    check("the prompt asks about exactly those fields",
          "case_title" in asked and "case_number" in asked and "petitioner" not in asked, asked[:200])
    check("an empty reply is recorded, not invented around",
          any("no parseable" in r["reason"] for r in found.rejected), str(found.rejected))

    detector.evidence_window = lambda _uid: []
    found = detector.detect(UID, noisy, generate=Model())
    check("a case with no text to check proposes nothing", found.outcome == "no_discrepancy" and not found.proposals)
    detector.evidence_window = lambda _uid: window(OPENING, CLOSING)
    check("with the model off, needing it is reported, not guessed",
          detector.detect(UID, noisy, generate=Model(), llm_enabled=False).outcome == "model_unavailable")

    # =======================================================================
    print("\n[2] Confidence alone admits nothing")

    def verdict(**kw) -> dict:
        base = {"field": "case_title", "verdict": "incorrect", "suggested_value": "Ram Kumar vs State of Bihar",
                "evidence_ref": "E1", "evidence_quote": "Ram Kumar ... Appellant Versus The State of Bihar",
                "confidence": 0.99, "reason": "The title block names the parties."}
        base.update(kw)
        return base

    states = detector.deterministic_states(noisy, window(OPENING, CLOSING))
    w = window(OPENING, CLOSING)

    def judge(item):
        return detector.validate_item(item, current=noisy, states=states, window=w)

    p, why = judge(verdict(suggested_value="Ram Kumar vs State of Bihar",
                           evidence_quote="Ram Kumar ... Appellant Versus The State of Bihar"))
    check("a quote whose value is split by the title block is refused — the value must be IN the quote",
          p is None and "not in the quoted words" in (why or ""), why)
    p, why = judge(verdict(evidence_quote="Shyam Lal ... Appellant Versus The State of Bihar", confidence=1.0))
    check("words the judgment does not contain are refused at confidence 1.0",
          p is None and "not in the cited passage" in (why or ""), why)
    p, why = judge(verdict(evidence_ref="E9"))
    check("a citation to a passage that was never supplied is refused", p is None and "not supplied" in (why or ""), why)
    # A title with no "v." form: the quote and value are both genuinely in the
    # passage, so the ONLY thing that can refuse it is the shape check.
    p, why = judge(verdict(suggested_value="Ram Kumar", evidence_quote="Ram Kumar ... Appellant"))
    check("a value that fails its field's shape check is refused",
          p is None and "shape check" in (why or ""), why)
    p, why = judge(verdict(verdict="correct"))
    check("'correct' is not a proposal", p is None and why == "correct")
    p, why = judge(verdict(verdict="cannot_determine"))
    check("'cannot_determine' is not a proposal", p is None and why == "cannot_determine")
    p, why = judge(verdict(field="case_number", verdict="missing", suggested_value="Criminal Appeal No. 123 of 2019",
                           evidence_quote="Criminal Appeal No. 123 of 2019", confidence="very"))
    check("an unusable confidence is refused", p is None and "confidence" in (why or ""), why)
    p, why = judge(verdict(field="court_name"))
    check("a field the rules already verified is not re-opened", p is None and "already verified" in (why or ""), why)

    long_quote = "Criminal Appeal No. 123 of 2019"
    p, why = judge(verdict(field="case_number", verdict="missing", suggested_value="Criminal Appeal No. 123 of 2019",
                           evidence_quote=long_quote, confidence=0.93))
    check("a supported proposal is admitted", p is not None, why)
    check("it carries where the words are", p is not None and p.highlight is not None
          and OPENING[p.highlight["start"]:p.highlight["end"]].lower() == long_quote.lower(), str(p and p.highlight))
    check("filling an empty field is substantive", p is not None and p.correction_class == F.SUBSTANTIVE)

    check("noise removal is classified as such",
          F.classify("case_title", "Aryan Gupta Waz vs State of Jharkhand", "Aryan Gupta vs State of Jharkhand") == F.NOISE_REMOVAL)
    check("'State of X' -> 'The State of X' is formatting",
          F.classify("respondent", "State of Jharkhand", "The State of Jharkhand") == F.FORMATTING)
    check("a party initial 'V.' is not mistaken for 'versus'", F.validate("petitioner", "V. R. Krishna Iyer")[0])

    fenced = "Sure!\n```json\n{\"fields\": [{\"field\": \"case_number\", \"verdict\": \"missing\"}]}\n```\nDone."
    check("a verdict wrapped in fences and chatter still parses", len(detector.parse_model_output(fenced)) == 1)
    check("a brace inside a string does not break parsing",
          len(detector.parse_model_output('{"fields": [{"reason": "uses { and }"}]}')) == 1)

    # =======================================================================
    print("\n[3] The policy")
    off = SimpleNamespace(healing_auto_apply=False, healing_auto_apply_formatting_threshold=0.98)
    on = SimpleNamespace(healing_auto_apply=True, healing_auto_apply_formatting_threshold=0.98)
    fmt = policy.PolicyInput(field="bench", correction_class=F.FORMATTING, confidence=0.99,
                             evidence_match="exact", conflict=False)
    eligible = {"fixture_field"}
    probe = policy.PolicyInput(field="fixture_field", correction_class=F.FORMATTING, confidence=0.99,
                               evidence_match="exact", conflict=False)

    d = policy.decide(probe, settings=off, eligible_fields=eligible)
    check("review-only by default: nothing auto-applies with the flag off", d.status == "pending" and not d.auto_apply)
    check("but whether it would have is recorded, for calibration", d.would_auto_apply is True)
    check("and the reason names the flag", any("HEALING_AUTO_APPLY" in r for r in d.reasons), str(d.reasons))
    d = policy.decide(probe, settings=on, eligible_fields=eligible)
    check("with the flag on, a safe formatting change on an eligible field auto-applies", d.auto_apply)
    for field in ("case_title", "petitioner", "respondent", "court_name", "judgment_date", "case_number"):
        d = policy.decide(policy.PolicyInput(field=field, correction_class=F.FORMATTING, confidence=1.0,
                                             evidence_match="exact", conflict=False),
                          settings=on, eligible_fields={field})
        check(f"{field} is never auto-applied, even at 1.0 and listed eligible", not d.auto_apply, str(d.reasons[:1]))
    check("below the class threshold it waits",
          not policy.decide(policy.PolicyInput(**{**probe.__dict__, "confidence": 0.97}), settings=on,
                            eligible_fields=eligible).auto_apply)
    check("noise removal always waits",
          not policy.decide(policy.PolicyInput(**{**probe.__dict__, "correction_class": F.NOISE_REMOVAL}),
                            settings=on, eligible_fields=eligible).auto_apply)
    check("conflicting evidence always waits",
          not policy.decide(policy.PolicyInput(**{**probe.__dict__, "conflict": True}), settings=on,
                            eligible_fields=eligible).auto_apply)
    check("an unmatched value always waits",
          not policy.decide(policy.PolicyInput(**{**probe.__dict__, "evidence_match": "none"}), settings=on,
                            eligible_fields=eligible).auto_apply)
    check("v1 enables no field for automatic correction", policy.AUTO_ELIGIBLE_FIELDS == frozenset())

    # =======================================================================
    print("\n[4] A proposal on a real case: review-only, evidence kept, nothing changed")
    source = source_version.current_source_version(UID)
    proposed_title = "Fixture Holdings Private Limited vs Union of Testland"
    passage_text = f"IN THE HIGH COURT ... {proposed_title} ... judgment"

    def make_proposal(field="case_title", value=proposed_title, klass=F.SUBSTANTIVE, conf=0.9, text=passage_text):
        return detector.Proposal(
            field=field, current_value=RAW.get(field) and str(RAW.get(field)), suggested_value=value,
            correction_class=klass, confidence=conf, reason="fixture",
            passage=detector.Passage(ref="E1", text=text, paragraph_uid="para-1", paragraph_number=1, page_number=1),
            quote=value, highlight={"start": text.find(value), "end": text.find(value) + len(value)},
            evidence_match="exact",
        )

    before_title = resolved("case_title")
    first = corrections.propose(make_proposal(), case_id=CASE_ID, case_uid=UID, source=source, model_version="fake:model")
    check("the proposal is recorded as pending", first and first["status"] == "pending", first and first["status"])
    check("with its evidence passage, quote and highlight",
          first["evidence"]["passage"]["text"] == passage_text and first["evidence"]["highlight"]["start"] >= 0)
    check("and what it was decided under",
          first["raw_data"]["model_version"] == "fake:model"
          and first["raw_data"]["policy_version"] == policy.POLICY_VERSION
          and first["raw_data"]["source_version_no"] == source["version_no"])
    check("readers still see the original value", resolved("case_title") == before_title)
    check("and no audit row claims anything happened", audit_modes(str(first["correction_uid"])) == [])
    check("the same finding twice is one proposal",
          corrections.propose(make_proposal(), case_id=CASE_ID, case_uid=UID, source=source, model_version="m") is None)

    other_title = "Fixture Holdings Pvt Ltd vs Union of Testland"
    second = corrections.propose(make_proposal(value=other_title, text=f"... {other_title} ..."),
                                 case_id=CASE_ID, case_uid=UID, source=source, model_version="fake:model")
    check("a disagreeing proposal is marked conflicting", second["conflict_status"] == "conflicting")
    check("and so is the one it disagrees with",
          fetch_one("SELECT conflict_status FROM metadata_correction_candidates WHERE id = %s", [first["id"]])
          ["conflict_status"] == "conflicting")

    # =======================================================================
    print("\n[5] Approve, supersede, revert — never touching legal_cases")
    fu, su = str(first["correction_uid"]), str(second["correction_uid"])
    execute("""
        INSERT INTO metadata_correction_candidates (correction_uid, case_id, case_uid, field_name, suggested_value,
                                                    confidence, source, status, evidence)
        VALUES (gen_random_uuid(), %s, %s, 'respondent', 'Nobody', 0.99, 'self_healing', 'pending', '{}'::jsonb)
    """, [CASE_ID, UID])
    bare = fetch_one("SELECT correction_uid FROM metadata_correction_candidates WHERE case_uid = %s AND evidence = '{}'::jsonb", [UID])
    check("a correction with no evidence cannot be approved",
          raises(corrections.CorrectionError, corrections.approve, str(bare["correction_uid"]), reviewer_id=None))

    corrections.approve(fu, reviewer_id=None, note="matches the cause title")
    check("approving puts the value in front of readers", resolved("case_title") == proposed_title)
    check("legal_cases is byte-identical", fingerprint() == before)
    check("an approve audit row records old and new",
          fetch_one("SELECT old_value, new_value FROM metadata_application_log l JOIN metadata_correction_candidates c ON c.id = l.correction_id WHERE c.correction_uid = %s AND application_mode = 'approve'", [fu])
          == {"old_value": before_title, "new_value": proposed_title})
    detail = corrections.get(fu)
    check("the original value stays visible after approval",
          detail["original_value"] == str(RAW["case_title"]) and detail["effective_value"] == proposed_title)
    check("approving twice is refused", raises(corrections.CorrectionError, corrections.approve, fu, reviewer_id=None))

    corrections.investigate(su, reviewer_id=None, note="two spellings in the source")
    check("needs-investigation is its own state", corrections.get(su)["status"] == "needs_investigation")
    corrections.approve(su, reviewer_id=None)
    check("approving the other supersedes the first", corrections.get(fu)["status"] == "superseded")
    check("so exactly one value is in effect", resolved("case_title") == other_title)

    corrections.revert(su, reviewer_id=None, reason="wrong spelling")
    check("reverting restores the value it replaced", resolved("case_title") == proposed_title)
    check("and the superseded correction is back in effect", corrections.get(fu)["status"] == "approved")
    corrections.revert(fu, reviewer_id=None, reason="checking the source again")
    check("reverting the last one falls back to the original extraction",
          resolved("case_title") == (None if RAW["case_title"] is None else str(RAW["case_title"])))
    check("reverting a pending correction is refused",
          raises(corrections.CorrectionError, corrections.revert, str(bare["correction_uid"]), reviewer_id=None))
    corrections.reject(str(bare["correction_uid"]), reviewer_id=None, reason="no support")
    check("a rejection is recorded with its reason", corrections.get(str(bare["correction_uid"]))["rejection_reason"] == "no support")
    check("the full trail survives, in order",
          audit_modes(fu) == ["approve", "supersede", "revert"] and audit_modes(su) == ["investigate", "approve", "revert"],
          f"{audit_modes(fu)} / {audit_modes(su)}")
    check("legal_cases is still byte-identical", fingerprint() == before)

    # =======================================================================
    print("\n[6] The audit log is append-only")
    check("UPDATE on the log is refused by the database",
          raises(psycopg2.Error, execute, "UPDATE metadata_application_log SET reason = 'rewritten' WHERE case_uid = %s", [UID]))
    check("DELETE on the log is refused by the database",
          raises(psycopg2.Error, execute, "DELETE FROM metadata_application_log WHERE case_uid = %s", [UID]))
    check("and the rows are unchanged",
          fetch_one("SELECT count(*) AS n FROM metadata_application_log WHERE case_uid = %s AND reason = 'rewritten'", [UID])["n"] == 0)

    # =======================================================================
    print("\n[7] Auto-apply, end to end, when a field is made eligible")
    real_never = policy.NEVER_AUTO_FIELDS
    court = str(RAW["court_name"])
    reformatted = court.upper() if court != court.upper() else court.lower()
    try:
        policy.NEVER_AUTO_FIELDS = real_never - {"court_name"}
        auto = corrections.propose(
            make_proposal(field="court_name", value=reformatted, klass=F.FORMATTING, conf=0.99, text=f"IN THE {reformatted}"),
            case_id=CASE_ID, case_uid=UID, source=source, model_version="fake:model",
            settings=on, eligible_fields={"court_name"},
        )
    finally:
        policy.NEVER_AUTO_FIELDS = real_never
    check("an eligible, safe, confident formatting change auto-applies", auto["status"] == "auto_applied")
    check("it is audited as automatic", audit_modes(str(auto["correction_uid"])) == ["auto_apply"])
    check("and in effect", resolved("court_name") == reformatted)
    check("legal_cases is still byte-identical", fingerprint() == before)
    corrections.revert(str(auto["correction_uid"]), reviewer_id=None, reason="found in review")
    check("an automatic correction can be reverted by a person", resolved("court_name") == court)
    guarded = corrections.propose(
        make_proposal(field="court_name", value=reformatted + " ", klass=F.FORMATTING, conf=0.99, text=f"IN THE {reformatted} "),
        case_id=CASE_ID, case_uid=UID, source=source, model_version="fake:model",
        settings=on, eligible_fields={"court_name"},
    )
    check("with the guard restored, the same change waits for review",
          guarded is not None and guarded["status"] == "pending", guarded and guarded["status"])

    # =======================================================================
    print("\n[8] Corrections and the Research Archive")
    analysis = {"source_content_hash": source["source_content_hash"],
                "generated_at": fetch_one("SELECT NOW() - INTERVAL '1 day' AS t")["t"]}
    level = archive.staleness(analysis, source, archive.corrections_since(UID))["level"]
    check("an identity correction after an analysis makes it critical", level == archive.CRITICAL, level)

    # =======================================================================
    print("\n[9] The queue")
    execute("DELETE FROM model_jobs WHERE case_uid = %s", [UID])
    job = queue.enqueue_heal(UID, source, priority=P2)
    check("a heal is queued", job["status"] == "queued" and job["priority"] == P2)
    again = queue.enqueue_heal(UID, source, priority=P3)
    check("the same version is one job", again["id"] == job["id"] and again["priority"] == P2)
    promoted = queue.enqueue_heal(UID, source, priority=P1)
    check("a more urgent request promotes it", promoted["priority"] == P1)
    check("P0 is refused — nobody waits on a queued job", raises(ValueError, queue.enqueue_heal, UID, source, priority=P0))
    changed = {**source, "metadata_hash": "a-different-raw-row"}
    check("a changed source is a new key, so the case is eligible again",
          queue.heal_dedupe_key(UID, changed) != queue.heal_dedupe_key(UID, source))

    claimed = queue.claim("check-worker")
    check("claim takes it and counts an attempt", claimed["id"] == job["id"] and claimed["attempts"] == 1)
    check("a second worker cannot take the same job", queue.claim("other-worker") is None)
    check("a failure is retryable with backoff", queue.fail(claimed, "boom") == "retryable")
    check("and not claimable until the backoff passes", queue.claim("check-worker") is None)
    check("backoff grows", queue.backoff_seconds(1) < queue.backoff_seconds(2) < queue.backoff_seconds(3))

    execute("UPDATE model_jobs SET next_attempt_at = NOW() WHERE id = %s", [job["id"]])
    c2 = queue.claim("check-worker")
    queue.release(c2, yielded=True)
    row = fetch_one("SELECT status, attempts, yields FROM model_jobs WHERE id = %s", [job["id"]])
    check("yielding refunds the attempt", row == {"status": "queued", "attempts": 1, "yields": 1}, str(row))

    c3 = queue.claim("check-worker")
    execute("UPDATE model_jobs SET locked_until = NOW() - INTERVAL '1 minute' WHERE id = %s", [job["id"]])
    c4 = queue.claim("rescuer")
    check("an expired lease is reclaimed by another worker", c4 and c4["id"] == job["id"] and c4["locked_by"] == "rescuer")
    execute("UPDATE model_jobs SET locked_until = NOW() - INTERVAL '1 minute' WHERE id = %s", [job["id"]])
    queue.claim("rescuer-2")
    final = fetch_one("SELECT status, last_error FROM model_jobs WHERE id = %s", [job["id"]])
    check("a lease that expires on the final attempt ends the job, not loops it",
          final["status"] == "permanently_failed" and "lease expired" in (final["last_error"] or ""), str(final))

    check("requeue refuses to requeue everything", raises(ValueError, queue.requeue))
    back = queue.requeue(status="permanently_failed", case_uid=UID)
    check("requeue brings a failed job back with attempts reset",
          len(back) == 1 and back[0]["status"] == "queued" and back[0]["attempts"] == 0)
    c5 = queue.claim("check-worker")
    queue.complete(c5, status="completed", result={"outcome": "no_discrepancy"})
    cached = queue.enqueue_heal(UID, source, priority=P2)
    check("a completed job is the cached answer — not re-run", cached["status"] == "completed")
    check("unless a user asks", queue.enqueue_heal(UID, source, priority=P1, requeue_finished=True)["status"] == "queued")
    stats = queue.stats()
    check("stats report every status", set(stats["by_status"]) >= {"queued", "running", "completed", "permanently_failed"})

    # =======================================================================
    print("\n[10] The job, for real")
    execute("DELETE FROM model_jobs WHERE case_uid = %s", [UID])
    detector.evidence_window = lambda _uid: window(f"IN THE HIGH COURT ... {proposed_title} ... Petitioner", CLOSING)
    real_current = W._current_values
    W._current_values = lambda _uid: {**{f: None for f in F.HEALABLE_FIELDS}, "case_title": "Fixture Holdings Pvt vs Testland"}
    reply = ('{"fields": [{"field": "case_title", "verdict": "incorrect", "suggested_value": "'
             + proposed_title + '", "evidence_ref": "E1", "evidence_quote": "' + proposed_title
             + '", "confidence": 0.91, "reason": "The cause title reads so."}]}')
    try:
        job = queue.enqueue_heal(UID, source, priority=P2)
        claimed = queue.claim("check-worker")
        status, result = W.run_heal_job(claimed, generate=Model(reply))
        check("a discrepancy the judgment supports is proposed", status == "completed" and result["outcome"] == "proposals",
              str(result.get("outcome")))
        created = result["corrections"]
        check("as a pending correction", created and created[0]["status"] == "pending", str(created))

        stale_job = {**claimed, "dedupe_key": "heal:" + UID + ":old:old"}
        status, result = W.run_heal_job(stale_job, generate=Model(reply))
        check("a job for a version that no longer exists is skipped",
              status == "skipped" and result["outcome"] == "superseded_by_new_version")

        m = Model()
        m.raise_with = httpx.ConnectError("Connection refused")
        check("an unreachable model is 'unavailable', not a failure",
              raises(W.ModelUnavailable, W.run_heal_job, claimed, generate=m))
    finally:
        W._current_values = real_current
        detector.evidence_window = real_window

    # =======================================================================
    print("\n[11] The worker takes only what the model can spare")
    execute("DELETE FROM model_jobs WHERE case_uid = %s", [UID])
    gate = ModelGate(1)
    outcomes: list[str] = []

    def runner_ok(job):
        outcomes.append("ran")
        return "completed", {"outcome": "no_discrepancy"}

    wk = W.HealingWorker(gate=gate, runner=runner_ok, poll_seconds=0.05, cooldown_seconds=0.4, worker_id="check")
    queue.enqueue_heal(UID, source, priority=P2)

    holding = threading.Event()
    release_it = threading.Event()

    def user_request():
        with gate.acquire(P0):
            holding.set()
            release_it.wait(3)

    t = threading.Thread(target=user_request)
    t.start()
    holding.wait(2)
    check("while a user generation runs, the worker takes nothing", wk.tick() == "model_busy" and not outcomes)
    release_it.set()
    t.join()
    check("nor in the cooldown just after it", wk.tick() == "model_busy" and not outcomes)
    time.sleep(0.45)
    check("once the model has been idle, it works", wk.tick() == "completed" and outcomes == ["ran"])

    def runner_yield(job):
        raise ModelYielded("user arrived")

    queue.requeue(case_uid=UID, status="completed")
    wk.runner = runner_yield
    time.sleep(0.45)
    check("a yielded job goes back in the queue", wk.tick() == "yielded"
          and fetch_one("SELECT status, attempts FROM model_jobs WHERE case_uid = %s", [UID]) == {"status": "queued", "attempts": 0})

    def runner_down(job):
        raise W.ModelUnavailable("model unreachable: refused")

    wk.runner = runner_down
    check("an outage defers without spending an attempt", wk.tick() == "deferred"
          and fetch_one("SELECT attempts FROM model_jobs WHERE case_uid = %s", [UID])["attempts"] == 0)
    check("and pauses the worker", wk.tick() == "paused")
    wk.paused_until = 0

    def runner_slow(job):
        time.sleep(1.2)
        return "completed", {}

    execute("UPDATE model_jobs SET next_attempt_at = NOW() WHERE case_uid = %s", [UID])
    wk.runner = runner_slow
    thread = threading.Thread(target=wk.tick)
    time.sleep(0.45)
    thread.start()
    time.sleep(0.3)
    wk.stop(timeout=0.1)
    thread.join()
    row = fetch_one("SELECT status FROM model_jobs WHERE case_uid = %s", [UID])
    check("a job still running at shutdown is handed back, not completed late", row["status"] == "queued", str(row))

    # =======================================================================
    print("\n[12] The review API")
    from fastapi.testclient import TestClient  # noqa: E402

    from Backend.healing import router as healing_router  # noqa: E402
    from Backend.main import app  # noqa: E402

    client = TestClient(app)
    r = client.get("/healing/corrections", params={"status": ""})
    check("the queue lists this case's corrections", r.status_code == 200 and r.json()["total"] >= 3, f"HTTP {r.status_code}")
    check("an unknown status filter is a 422", client.get("/healing/corrections", params={"status": "nope"}).status_code == 422)
    pending = corrections.propose(make_proposal(field="respondent", value="Union of Testland", text="... Union of Testland ... Respondent"),
                                  case_id=CASE_ID, case_uid=UID, source=source, model_version="fake:model")
    pu = str(pending["correction_uid"])
    r = client.get(f"/healing/corrections/{pu}")
    check("a correction's detail carries evidence, original value and audit",
          r.status_code == 200 and {"evidence", "original_value", "audit"} <= set(r.json()))
    check("the case chip says it needs review", client.get(f"/healing/cases/{UID}").json()["state"] == "needs_review")
    r = client.post(f"/healing/corrections/{pu}/approve", json={"note": "api"})
    check("approve through the API", r.status_code == 200 and r.json()["status"] == "approved", f"HTTP {r.status_code}")
    check("approving again is a 409", client.post(f"/healing/corrections/{pu}/approve").status_code == 409)
    check("an unknown correction is a 404",
          client.post("/healing/corrections/00000000-0000-0000-0000-000000000000/reject").status_code == 404)
    health = client.get(f"/healing/cases/{UID}").json()
    check("the chip lists the corrected field with its original",
          any(c["field"] == "respondent" and c["value"] == "Union of Testland" for c in health["corrected_fields"]),
          str(health["corrected_fields"]))
    check("verify queues at P1", client.post(f"/healing/cases/{UID}/verify").json()["job"]["priority"] == P1)
    check("requeue with no filter is a 422", client.post("/healing/queue/requeue", json={}).status_code == 422)
    stats = client.get("/healing/queue/stats").json()
    check("stats include the scheduler and the auto-apply flag",
          "scheduler" in stats and stats["auto_apply_enabled"] is False)

    real_fetch = healing_router.fetch_one
    healing_router.fetch_one = lambda *a, **k: {"role": "member"}
    try:
        check("a non-admin cannot change metadata",
              client.post(f"/healing/corrections/{pu}/revert").status_code == 403)
    finally:
        healing_router.fetch_one = real_fetch
    client.post(f"/healing/corrections/{pu}/revert", json={"note": "cleanup"})

    print("\n[13] The original judgment")
    check("legal_cases was never written, start to finish", fingerprint() == before)
finally:
    detector.evidence_window = real_window
    cleanup()
    print(f"\n  cleaned up ({fetch_one('SELECT count(*) AS n FROM metadata_correction_candidates WHERE case_uid = %s', [UID])['n']} corrections left)")

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
