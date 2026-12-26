"""Self-healing checks — evidence-backed, policy-controlled, audited, reversible.

The properties the review brief made non-negotiable, each asserted:

  * rules first: metadata the judgment already confirms costs no model call;
  * a model's answer becomes a proposal only if its quoted words are really in the
    judgment and the value is really in the quote — confidence alone admits nothing;
  * review-only by default; with auto-apply on, identity / party / court / date
    fields are still never auto-applied, and conflicts never are;
  * approving changes what readers see and **never writes `legal_cases`**;
  * revert restores the previous value; every action leaves an immutable audit row;
  * healing jobs go through the Request Manager (request orchestration v3): they
    dedupe per source version, are promoted by a more urgent request, retry with
    backoff, are reclaimed from dead leases, refund yields and outages, and requeue
    on request;
  * the AI pool never takes a healing job while user work holds or has just used
    the model, or while the model is known to be down.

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

os.environ["ORCHESTRATION_WORKERS_ENABLED"] = "false"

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
from Backend.llm.scheduler import P0, P1, P2, P3, ModelGate, set_gate  # noqa: E402
from Backend.config import get_settings  # noqa: E402
from Backend.orchestration import outbox, runtime, store, workers  # noqa: E402
from Backend.orchestration.contracts import DependencyState, QueueClass  # noqa: E402
from Backend.orchestration.health import get_health  # noqa: E402
from Backend.orchestration.queues import get_queue  # noqa: E402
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
      AND NOT EXISTS (SELECT 1 FROM orch_jobs j WHERE j.case_uid = c.case_uid)
      AND NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = c.case_uid)
    ORDER BY c.id LIMIT 1
    """
)
UID, CASE_ID = CASE["case_uid"], CASE["id"]
RAW = source_version.load_raw_case(UID)


AUDIT_MARK = fetch_one("SELECT COALESCE(max(id), 0) AS m FROM audit_events")["m"]


def delete_jobs() -> None:
    """Every orchestration row a healing job for this case left: jobs, their
    workflows and requests, events, provenance, and this run's audit tail."""
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id, request_id, workflow_id FROM orch_jobs WHERE case_uid = %s", [UID])
        rows = cur.fetchall()
        jobs = [r["id"] for r in rows]
        requests = sorted({r["request_id"] for r in rows if r["request_id"]})
        # Outbox before jobs: the relay locks an outbox row and then its job.
        cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [jobs])
        cur.execute("DELETE FROM ai_provenance WHERE job_id = ANY(%s)", [jobs])
        cur.execute("UPDATE orch_requests SET workflow_id = NULL WHERE id = ANY(%s)", [requests])
        cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [jobs])
        cur.execute("DELETE FROM orch_workflows WHERE request_id = ANY(%s)", [requests])
        cur.execute("DELETE FROM orch_requests WHERE id = ANY(%s)", [requests])


def cleanup() -> None:
    delete_jobs()
    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        cur.execute("DELETE FROM metadata_application_log WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM metadata_correction_candidates WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM case_source_versions WHERE case_uid = %s", [UID])
        cur.execute("DELETE FROM audit_events WHERE id > %s", [AUDIT_MARK])
        cur.execute("DELETE FROM dependency_health_events WHERE detail LIKE %s", ["%healing check%"])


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
    print("\n[9] The queue — healing is an orchestration operation now")
    delete_jobs()
    job = queue.enqueue_heal(UID, source, priority=P2)
    check("a heal is queued", job["status"] == "queued" and job["priority"] == P2 and job["operation"] == "metadata.heal")
    again = queue.enqueue_heal(UID, source, priority=P3)
    check("the same version is one job", again["id"] == job["id"] and again["priority"] == P2)
    promoted = queue.enqueue_heal(UID, source, priority=P1)
    check("a more urgent request promotes it", promoted["id"] == job["id"] and promoted["priority"] == P1)
    check("P0 is refused — nobody waits on a queued job", raises(ValueError, queue.enqueue_heal, UID, source, priority=P0))
    changed = {**source, "metadata_hash": "a-different-raw-row"}
    check("a changed source is a new key, so the case is eligible again",
          queue.heal_dedupe_key(UID, changed) != queue.heal_dedupe_key(UID, source))
    audit_row = fetch_one("SELECT count(*) AS n FROM audit_events WHERE job_id IS NULL AND request_id = %s "
                          "AND event_type = 'AI_ANALYSIS_REQUESTED'", [fetch_one(
                              "SELECT request_id FROM orch_jobs WHERE id = %s", [job["id"]])["request_id"]])
    check("queuing it went through the Request Manager (audited, versioned)", audit_row["n"] == 1
          and bool((fetch_one("SELECT version_snapshot FROM orch_jobs WHERE id = %s", [job["id"]])["version_snapshot"] or {}).get("inputs", {}).get("case")))

    outbox.deliver_batch()
    item = get_queue().pop("ai", max_gate_priority=3)
    check("the relay puts it on the AI queue", item is not None and item.job_id == job["id"],
          f"{item} vs {job['id']} status={fetch_one('SELECT status FROM orch_jobs WHERE id = %s', [job['id']])}")
    claimed = store.claim(job["id"], "check-worker", 60, deadline_s=None)
    check("claim takes it and counts an attempt", claimed and claimed["attempts"] == 1)
    check("a second worker cannot take the same job", store.claim(job["id"], "other-worker", 60, deadline_s=None) is None)
    execute("UPDATE orch_jobs SET status = 'queued', locked_by = NULL, attempts = 0 WHERE id = %s", [job["id"]])

    real_run = W.run_heal_job

    def run_with(runner):
        W.run_heal_job = runner
        try:
            return runtime.execute_job(job["id"], "check-worker")
        finally:
            W.run_heal_job = real_run

    def boom(*a, **k):
        raise RuntimeError("boom")

    check("a failure is retried with backoff", run_with(boom) == "retrying"
          and queue.latest_for_case(UID)["status"] == "retryable")
    delivered_now = outbox.deliver_batch()
    check("and not claimable until the backoff passes", delivered_now == 0 and not get_queue().contains(job["id"]),
          f"delivered {delivered_now}")
    check("backoff grows", runtime._backoff_s(1) < runtime._backoff_s(3) * 0.34 * 3 + 1e-9
          and runtime.BACKOFF_BASE_S * 0.5 <= runtime._backoff_s(1) <= runtime.BACKOFF_BASE_S * 1.5)

    def yielded(*a, **k):
        raise ModelYielded("user arrived")

    attempts_before = fetch_one("SELECT attempts FROM orch_jobs WHERE id = %s", [job["id"]])["attempts"]
    check("yielding hands the job back", run_with(yielded) == "yielded")
    row = fetch_one("SELECT status, attempts FROM orch_jobs WHERE id = %s", [job["id"]])
    check("and refunds the attempt", row == {"status": "queued", "attempts": attempts_before}, str(row))

    def down(*a, **k):
        raise W.ModelUnavailable("model unreachable: refused")

    check("an outage defers the job", run_with(down) == "deferred")
    row = fetch_one("SELECT attempts, next_attempt_at > NOW() + INTERVAL '60 seconds' AS later FROM orch_jobs WHERE id = %s",
                    [job["id"]])
    check("without spending an attempt, and not for a while", row["attempts"] == attempts_before and row["later"], str(row))

    execute("UPDATE orch_jobs SET attempts = max_attempts - 1 WHERE id = %s", [job["id"]])
    store.claim(job["id"], "dead-worker", 60, deadline_s=None)
    execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 minute' WHERE id = %s", [job["id"]])
    workers.watchdog_pass()
    final = queue.latest_for_case(UID)
    check("a lease that expires on the final attempt ends the job, not loops it",
          final["status"] == "permanently_failed" and final["orchestration_status"] == "dead_letter", str(final["status"]))

    check("requeue refuses to requeue everything", raises(ValueError, queue.requeue))
    back = queue.requeue(status="permanently_failed", case_uid=UID)
    check("requeue brings a failed job back with attempts reset",
          len(back) == 1 and back[0]["status"] == "queued" and back[0]["attempts"] == 0)

    check("a completed check is recorded as completed",
          run_with(lambda *a, **k: ("completed", {"outcome": "no_discrepancy"})) == "succeeded"
          and queue.latest_for_case(UID)["status"] == "completed")
    cached = queue.enqueue_heal(UID, source, priority=P2)
    check("a completed job is the cached answer — not re-run", cached["status"] == "completed")
    check("unless a user asks", queue.enqueue_heal(UID, source, priority=P1, requeue_finished=True)["status"] == "queued")
    stats = queue.stats()
    check("stats report every status", set(stats["by_status"]) >= {"queued", "running", "completed", "permanently_failed"})

    # =======================================================================
    print("\n[10] The job, for real")
    delete_jobs()
    detector.evidence_window = lambda _uid: window(f"IN THE HIGH COURT ... {proposed_title} ... Petitioner", CLOSING)
    real_current = W._current_values
    W._current_values = lambda _uid: {**{f: None for f in F.HEALABLE_FIELDS}, "case_title": "Fixture Holdings Pvt vs Testland"}
    reply = ('{"fields": [{"field": "case_title", "verdict": "incorrect", "suggested_value": "'
             + proposed_title + '", "evidence_ref": "E1", "evidence_quote": "' + proposed_title
             + '", "confidence": 0.91, "reason": "The cause title reads so."}]}')
    try:
        job = queue.enqueue_heal(UID, source, priority=P2)
        job_like = {"case_uid": UID, "dedupe_key": job["dedupe_key"], "priority": P2, "job_uid": job["job_uid"]}
        status, result = W.run_heal_job(job_like, generate=Model(reply))
        check("a discrepancy the judgment supports is proposed", status == "completed" and result["outcome"] == "proposals",
              str(result.get("outcome")))
        created = result["corrections"]
        check("as a pending correction", created and created[0]["status"] == "pending", str(created))

        stale_job = {**job_like, "dedupe_key": "heal:" + UID + ":old:old"}
        status, result = W.run_heal_job(stale_job, generate=Model(reply))
        check("a job for a version that no longer exists is skipped",
              status == "skipped" and result["outcome"] == "superseded_by_new_version")

        m = Model()
        m.raise_with = httpx.ConnectError("Connection refused")
        check("an unreachable model is 'unavailable', not a failure",
              raises(W.ModelUnavailable, W.run_heal_job, job_like, generate=m))

        # End to end through the executor: the proposal is audited with provenance.
        execute("DELETE FROM metadata_correction_candidates WHERE case_uid = %s AND status = 'pending'", [UID])
        import Backend.llm.adapter as adapter_module

        real_bg = adapter_module.generate_background_completion
        adapter_module.generate_background_completion = Model(reply)
        try:
            ended = runtime.execute_job(job["id"], "check-worker")
        finally:
            adapter_module.generate_background_completion = real_bg
        check("the metadata.heal job succeeds through the runtime", ended == "succeeded", ended)
        check("its result names the proposal", (queue.latest_for_case(UID)["result"] or {}).get("outcome") == "proposals")
        check("and an AI provenance row links the job to its evidence", fetch_one(
            "SELECT count(*) AS n FROM ai_provenance WHERE job_id = %s AND result_type = 'heal_check'", [job["id"]])["n"] == 1)
    finally:
        W._current_values = real_current
        detector.evidence_window = real_window

    # =======================================================================
    print("\n[11] The AI pool takes healing work only when the model can spare it")
    delete_jobs()
    gate = ModelGate(1)
    set_gate(gate)
    settings = get_settings()
    real_cooldown = settings.model_idle_cooldown_seconds
    settings.model_idle_cooldown_seconds = 0.4
    pool = workers.Pool(SimpleNamespace(stop_event=threading.Event()), QueueClass.AI, 1, max_size=1)
    try:
        heal = queue.enqueue_heal(UID, source, priority=P2)
        outbox.deliver_batch()

        holding = threading.Event()
        release_it = threading.Event()

        def user_request():
            with gate.acquire(P0):
                holding.set()
                release_it.wait(3)

        t = threading.Thread(target=user_request)
        t.start()
        holding.wait(2)
        check("while a user generation runs, the pool takes no P2 work", pool._pop(None) is None)
        release_it.set()
        t.join()
        check("nor in the cooldown just after it", pool._pop(None) is None)
        health = get_health()
        time.sleep(0.45)
        health.set("ollama", DependencyState.UNAVAILABLE, "healing check")
        check("nor while the model is known to be down", pool._pop(None) is None)
        health.set("ollama", DependencyState.AVAILABLE, "restored by healing check")
        taken = pool._pop(None)
        check("once the model has been idle, it takes the job", taken is not None and taken.job_id == heal["id"],
              f"{taken} vs {heal['id']} {heal['status']}")

        def slow(job_like, **kw):
            for _ in range(60):
                time.sleep(0.05)
                runtime.current().checkpoint()
            return "completed", {}

        W.run_heal_job = slow
        runner = threading.Thread(target=runtime.execute_job, args=(heal["id"], "check-worker"))
        runner.start()
        time.sleep(0.4)
        runtime.shutdown_in_process("check shutdown")
        runner.join(10)
        W.run_heal_job = real_run
        row = fetch_one("SELECT status, attempts FROM orch_jobs WHERE id = %s", [heal["id"]])
        check("a job still running at shutdown is handed back, not completed late",
              row["status"] == "queued" and row["attempts"] == 0, str(row))
    finally:
        W.run_heal_job = real_run
        settings.model_idle_cooldown_seconds = real_cooldown
        set_gate(None)
        get_queue().clear()

    # =======================================================================
    print("\n[12] The review API")
    from fastapi.testclient import TestClient  # noqa: E402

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

    # Changing the shared corpus is the Madhav.ai team's call — not an
    # organization owner's. The dev user is platform staff while AUTH_DISABLED;
    # without that, the same owner is refused.
    from Backend.services.dev_context import get_dev_context  # noqa: E402

    dev_user = int(get_dev_context()["user_id"])
    staff = fetch_one("SELECT role FROM platform_staff WHERE user_id = %s", [dev_user])
    execute("DELETE FROM platform_staff WHERE user_id = %s", [dev_user])
    try:
        check("an organization owner who is not platform staff cannot change metadata",
              client.post(f"/healing/corrections/{pu}/revert").status_code == 403)
        check("nor re-check a case", client.post(f"/healing/cases/{UID}/verify").status_code == 403)
    finally:
        if staff:
            execute("INSERT INTO platform_staff (user_id, role) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                    [dev_user, staff["role"]])
    client.post(f"/healing/corrections/{pu}/revert", json={"note": "cleanup"})

    print("\n[13] The original judgment")
    check("legal_cases was never written, start to finish", fingerprint() == before)
finally:
    detector.evidence_window = real_window
    cleanup()
    print(f"\n  cleaned up ({fetch_one('SELECT count(*) AS n FROM metadata_correction_candidates WHERE case_uid = %s', [UID])['n']} corrections left)")

# ===========================================================================
# Appended at the END deliberately: a section inserted mid-file consumes the
# canned answers the sections above depend on.
print("\n[14] The corpus review queue is platform work, and refuses everyone else")

# Aryan's objection, asserted rather than assumed. The six routes that CHANGE a
# correction were guarded from the start; the three that merely READ the queue
# were not, so any signed-in lawyer could list every pending correction to the
# shared corpus and open each one. Nothing could be written through them, but
# the queue names the judgment, the field in doubt, the current value and what
# was proposed instead -- and this module's own docstring says the capability
# goes to the platform team "never to an organization's owner".
#
# A non-platform caller is simulated at the decision point: `require_capability`
# is the one thing every guard here funnels through, and both `_may_read` and
# `_reviewer` import it inside the function, so patching the module attribute
# reaches them.
import Backend.authz.guard as _guard  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from Backend.main import app  # noqa: E402

_real_require = _guard.require_capability


class _Refused:
    """The shape `AccessDenied` needs: it does `super().__init__(decision.reason)`.

    Passing a bare string raises AttributeError inside the handler and the route
    answers 500, which looks exactly like the guard not being there at all --
    the first version of this section did that and reported nine false failures.
    """

    allowed = False
    reason = "not platform staff"


def _deny_corpus_review(capability, *a, **kw):
    if capability == "platform.corpus.review":
        raise _guard.AccessDenied(_Refused(), not_found=False)
    return _real_require(capability, *a, **kw)


_guard.require_capability = _deny_corpus_review
try:
    c = TestClient(app, raise_server_exceptions=False)
    zero = "00000000-0000-0000-0000-000000000000"
    refused = [
        ("GET", "/healing/corrections", lambda: c.get("/healing/corrections")),
        ("GET", "/healing/corrections/{uid}", lambda: c.get(f"/healing/corrections/{zero}")),
        ("GET", "/healing/queue/stats", lambda: c.get("/healing/queue/stats")),
        ("POST", "/healing/corrections/{uid}/approve", lambda: c.post(f"/healing/corrections/{zero}/approve")),
        ("POST", "/healing/corrections/{uid}/reject", lambda: c.post(f"/healing/corrections/{zero}/reject")),
        ("POST", "/healing/corrections/{uid}/investigate", lambda: c.post(f"/healing/corrections/{zero}/investigate")),
        ("POST", "/healing/corrections/{uid}/revert", lambda: c.post(f"/healing/corrections/{zero}/revert")),
        ("POST", "/healing/cases/{uid}/verify", lambda: c.post(f"/healing/cases/{UID}/verify")),
        ("POST", "/healing/queue/requeue", lambda: c.post("/healing/queue/requeue", json={"status": "retryable"})),
    ]
    for method, name, call in refused:
        got = call().status_code
        # 403 is the claim. A 404 would also deny, but it would deny by pretending
        # the route is absent, and these routes are not secret -- the queue is.
        check(f"{method} {name} is refused", got == 403, f"HTTP {got}")

    # The one deliberate exception, and it must keep working: the metadata chip
    # beside a judgment is shown to every reader and answers only about the one
    # judgment in front of them.
    chip = c.get(f"/healing/cases/{UID}")
    check("the per-judgment metadata chip still answers a lawyer", chip.status_code == 200,
          f"HTTP {chip.status_code}")
finally:
    _guard.require_capability = _real_require

# And the guard is back, so a platform reader is served again.
check("restoring the guard restores platform access",
      TestClient(app).get("/healing/corrections").status_code == 200)

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
