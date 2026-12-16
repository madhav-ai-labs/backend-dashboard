"""How later judgments speak of an authority, read from their own paragraphs.

    check(matter_uid, case_uid)       read more citing judgments, keep what was found
    view(matter_uid, case_uid)        what has been read so far, grouped, with each passage
    network(matter_uid, case_uid)     who cites it and what it cites, grouped, not a wall of names

This corpus records that one judgment cites another, and nothing about how:
there is no "followed" or "overruled" in it. So treatment here is **derived**.
For each citing judgment, the paragraphs that contain the authority's citation
are found, and the sentence around the citation is read for the words courts
use: followed, applied, relied on, approved, explained, distinguished, doubted,
questioned, criticised, overruled, reversed.

What that can and cannot say is built into what is returned:

* **Every finding is a passage.** The citing paragraph is kept and shown with
  the word that was read in it. Nothing is asserted that cannot be read there.
* **`stated` or `indicated`.** `stated`: the word is in the sentence that cites
  the authority. `indicated`: it is elsewhere in the same paragraph. A sentence
  that reports counsel's submission ("learned counsel relied on…") is recorded
  as `referred`, not as the court's treatment, and so is a negated word
  ("has not been overruled").
* **It says how far it looked.** How many judgments cite the authority, how
  many were read, in how many the citation could be found in the text at all.
  Citation links in this corpus were made automatically; where the citation is
  not in the citing judgment's text, nothing is concluded from that link.
* **It never says "good law".** With no negative word found, the sentence is
  the specification's: "No identified contrary treatment found within the
  searched sources as of [date]. Review scope."

`authority_treatments` holds what was read. It is about public judgments and
belongs to no matter; the run and the trail entry that record *that a matter
checked* are the matter's.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.facts import ContextError
from Backend.casespace.research import access, coverage
from Backend.casespace.research import search as research_search
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

METHOD_VERSION = "treatment-rules-2"
RELATIONS: tuple[str, ...] = ("followed", "applied", "relied_on", "approved", "explained", "distinguished",
                              "doubted", "questioned", "criticised", "overruled", "reversed", "referred")
GROUPS: dict[str, tuple[str, ...]] = {
    "positive": ("followed", "applied", "relied_on", "approved"),
    "neutral": ("explained", "referred"),
    "negative": ("distinguished", "doubted", "questioned", "criticised", "overruled", "reversed"),
}
LABELS = {"followed": "Followed", "applied": "Applied", "relied_on": "Relied on", "approved": "Approved",
          "explained": "Explained", "distinguished": "Distinguished", "doubted": "Doubted",
          "questioned": "Questioned", "criticised": "Criticised", "overruled": "Overruled", "reversed": "Reversed",
          "referred": "Referred to"}
#: Most serious first: the word that decides a sentence carrying several.
#: Each pattern is the word as courts use it of an authority. "As follows",
#: "the following", "followed by", "the order questioned in appeal" and "the
#: High Court affirmed" are ordinary English and are deliberately not matched.
_OF_AUTHORITY = r"(?:decision|judgment|case|ratio|view|dictum|law laid down|principle|principles|authority|ruling)"
_CUES: tuple[tuple[str, re.Pattern[str]], ...] = tuple((name, re.compile(pattern, re.IGNORECASE)) for name, pattern in (
    ("overruled", r"\boverrul(?:ed|es|ing)\b|\bno longer good law\b"),
    ("reversed", r"\b(?:was|is|been|stands?) reversed\b"),
    ("doubted", r"\bdoubt(?:ed|ing) the correctness\b|\bcorrectness\b[^.]{0,60}\bdoubted\b|"
                r"\bdoubted\b[^.]{0,60}\b" + _OF_AUTHORITY + r"\b"),
    ("questioned", r"\bcorrectness\b[^.]{0,60}\bquestioned\b|\brequires? reconsideration\b|"
                   r"\breferred to a larger bench\b|\bquestioned\b[^.]{0,40}\b" + _OF_AUTHORITY + r"\b"),
    ("criticised", r"\bcritici[sz]ed\b"),
    ("distinguished", r"\bdistinguish(?:ed|able)\b|\bdistinguishing\b[^.]{0,40}\b" + _OF_AUTHORITY + r"\b"),
    ("followed", r"\bfollowed\b(?!\s+by\b)|\bfollowing\s+(?:the\s+)?" + _OF_AUTHORITY + r"\b"),
    ("approved", r"\bapproved\b|\bwith approval\b|\bapproving(?:ly)?\b"),
    ("applied", r"\b" + _OF_AUTHORITY + r"\b[^.]{0,80}\bappl(?:ied|ies|ying)\b|"
                r"\bappl(?:ied|ying)\b[^.]{0,60}\b" + _OF_AUTHORITY + r"\b"),
    ("relied_on", r"\brel(?:ied|ying)\s+(?:on|upon)\b|\b(?:placed|placing|places)\s+reliance\b|"
                  r"\breliance\b[^.]{0,30}\b(?:on|upon)\b"),
    ("explained", r"\bexplained\b|\bclarified\b"),
))
#: A favourable or neutral word is the court's treatment of *this* authority
#: only where it sits with the citation. Elsewhere in a long paragraph it is as
#: likely to be about something else, so it is not counted. A word of contrary
#: treatment anywhere in the paragraph is kept, marked `indicated`: better that
#: a lawyer is sent to read a passage that turns out to concern another case
#: than that one is missed.
_NEEDS_CITATION = frozenset({"followed", "approved", "applied", "relied_on", "explained"})
_COUNSEL = re.compile(r"\b(?:counsel|advocate|solicitor|attorney|submitted|submits|contended|contends|argued|urged|"
                      r"submission|on behalf of)\b", re.IGNORECASE)
_NEGATION = re.compile(r"\b(?:not|never|cannot|can not|nor|without being|has not been|have not been|was not|"
                       r"were not|is not)\s+(?:been\s+|be\s+|yet\s+)?$", re.IGNORECASE)
_SENTENCE = re.compile(r"(?<=[.;?!])\s+(?=[A-Z\"“(])")
_RESOLVED = ("resolved", "resolved_fuzzy")
READ_PER_CHECK = 40


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def _keys(citations: list[str]) -> list[str]:
    """How an authority's citations are written, folded for finding in text."""
    out = []
    for c in citations:
        key = re.sub(r"[^a-z0-9 ]+", " ", _flat(c).casefold())
        key = " ".join(key.split())
        if len(key) >= 8 and re.search(r"\d", key) and key not in out:
            out.append(key)
    return out


def _fold(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", _flat(text).casefold()).split())


def classify(paragraph: str, keys: list[str]) -> list[dict[str, Any]] | None:
    """Read one citing paragraph. None when the authority's citation is not in
    it. Otherwise what was read: the reading that sits with the citation, and
    beside it the most serious word of contrary treatment found anywhere in
    the paragraph, if that is a different one."""
    flat = _flat(paragraph)
    sentences = [s for s in _SENTENCE.split(flat) if s.strip()]
    citing = [i for i, sentence in enumerate(sentences) if any(k in _fold(sentence) for k in keys)]
    if not citing:
        if not any(k in _fold(flat) for k in keys):
            return None
        citing = []                                  # the citation straddles a sentence break: the paragraph has it
    best: dict[str, Any] | None = None
    worst: dict[str, Any] | None = None
    severity = [name for name, _pattern in _CUES]
    for i, sentence in enumerate(sentences):
        near = i in citing or (i - 1) in citing      # the citing sentence, and the one that follows it
        counsel = bool(_COUNSEL.search(sentence))
        for relation, pattern in _CUES:
            m = pattern.search(sentence)
            if m is None:
                continue
            negated = bool(_NEGATION.search(sentence[:m.start()]))
            if relation in _NEEDS_CITATION and not near:
                continue
            found = {"relation": "referred" if (counsel or negated) else relation,
                     "strength": "stated" if near else "indicated", "cue": m.group(0),
                     "note": "in a submission of counsel" if counsel else "negated" if negated else None}
            rank = (0 if found["strength"] == "stated" else 1, 0 if found["relation"] != "referred" else 1)
            if best is None or rank < best["_rank"]:
                best = {**found, "_rank": rank}
            if found["relation"] in GROUPS["negative"] and (
                    worst is None or severity.index(found["relation"]) < severity.index(worst["relation"])):
                worst = dict(found)
            break                                    # the most serious word in this sentence decides it
    if best is None:
        return [{"relation": "referred", "strength": "stated", "cue": None, "note": None}]
    best.pop("_rank")
    out = [best]
    if worst is not None and worst["relation"] != best["relation"]:
        out.append(worst)
    return out


def _citations(case_uid: str) -> tuple[dict[str, Any], list[str]]:
    row = fetch_one("SELECT case_uid, primary_citation, neutral_citation, all_citations FROM legal_cases "
                    "WHERE case_uid = %s", [case_uid])
    if row is None:
        raise ContextError("not_found", "That judgment is not in the corpus on this deployment.", status=404)
    known = [c for c in (row.get("primary_citation"), row.get("neutral_citation"), *(row.get("all_citations") or []))
             if c]
    cited_as = fetch_all("SELECT DISTINCT target_citation FROM case_relationships WHERE target_case_uid = %s "
                         "AND target_citation IS NOT NULL LIMIT 40", [case_uid])
    return dict(row), _keys(known + [r["target_citation"] for r in cited_as])


def _year_of(case_uid: str) -> int | None:
    """The year a judgment was handed down, or None where the corpus omits it."""
    row = fetch_one("SELECT judgment_year FROM legal_cases WHERE case_uid = %s", [case_uid])
    return row["judgment_year"] if row and row["judgment_year"] is not None else None


def _citing_screened(case_uid: str) -> tuple[list[dict[str, Any]], int]:
    """The judgments citing this one, and how many impossible edges were dropped.

    ⚠️ `case_relationships` is wrong often enough that it cannot be shown as it
    stands. Measured on this database 16 Dec 2026: **32,055 of 81,076 resolved
    edges (39.5%) point forward in time** — the judgment is recorded as citing one
    handed down after it. The cause is in the extraction: `primary_citation` is
    usually an authority the judgment *quotes*, so the edge is stored backwards,
    and the newer the judgment the worse it gets (a 2025 decision reported 105
    judgments citing it, 103 of them older than it).

    A judgment cannot cite one that did not exist yet, so an edge that says it
    did is dropped here. This is a read-side screen inside CaseSpace's own
    queries: the corpus belongs to another project and is never written from
    here.

    ⚠️ **An unknown year is kept, not dropped.** Unknown is not impossible, and
    dropping undatable edges would hide real citations to make a count look
    clean. Same year is kept too — citing a judgment handed down earlier the same
    year is ordinary.

    ⚠️ The count comes back so callers can **say** what was dropped. A screen
    that quietly improves a number is the same dishonesty in the other
    direction.
    """
    rows = fetch_all(
        "SELECT r.source_case_uid AS uid, max(c.judgment_year) AS year FROM case_relationships r "
        "JOIN legal_cases c ON c.case_uid = r.source_case_uid WHERE r.target_case_uid = %s "
        "AND r.resolution_status = ANY(%s) AND r.source_case_uid <> r.target_case_uid GROUP BY 1 "
        "ORDER BY year DESC NULLS LAST, uid", [case_uid, list(_RESOLVED)])
    cited_year = _year_of(case_uid)
    if cited_year is None:
        return rows, 0
    kept = [r for r in rows if r["year"] is None or r["year"] >= cited_year]
    return kept, len(rows) - len(kept)


def _citing(case_uid: str) -> list[dict[str, Any]]:
    """The judgments recorded as citing this one, screened and most recent first."""
    return _citing_screened(case_uid)[0]


def read(case_uid: str, *, limit: int = READ_PER_CHECK) -> dict[str, int]:
    """Read up to `limit` citing judgments that have not been read under this
    version of the rules, and keep what is found. Belongs to no matter."""
    _row, keys = _citations(case_uid)
    done = {r["citing_case_uid"] for r in fetch_all(
        "SELECT citing_case_uid FROM authority_treatment_checks WHERE cited_case_uid = %s AND method_version = %s",
        [case_uid, METHOD_VERSION])}
    todo = [c["uid"] for c in _citing(case_uid) if c["uid"] not in done][:max(1, int(limit))]
    out = {"read": 0, "located": 0, "passages": 0}
    if not todo or not keys:
        return out
    # Any paragraph of a citing judgment that contains one of the citations.
    paragraphs = fetch_all(
        "SELECT case_uid, paragraph_number, page_number, para_text FROM legal_paragraphs WHERE case_uid = ANY(%s) "
        "AND regexp_replace(lower(regexp_replace(para_text, '[^A-Za-z0-9 ]+', ' ', 'g')), '\\s+', ' ', 'g') "
        "LIKE ANY(%s) ORDER BY case_uid, paragraph_number LIMIT 2000", [todo, [f"%{k}%" for k in keys]])
    by_case: dict[str, list[dict[str, Any]]] = {}
    for p in paragraphs:
        by_case.setdefault(p["case_uid"], []).append(p)
    with db_cursor(commit=True) as cur:
        for uid in todo:
            found = 0
            cur.execute("DELETE FROM authority_treatments WHERE cited_case_uid = %s AND citing_case_uid = %s",
                        [case_uid, uid])
            for p in by_case.get(uid, [])[:6]:
                verdicts = classify(p["para_text"], keys)
                if verdicts is None:
                    continue
                found += 1
                for verdict in verdicts:
                    cur.execute(
                        "INSERT INTO authority_treatments (cited_case_uid, citing_case_uid, relation, strength, "
                        "cue, passage, paragraph_number, page_number, method, method_version) "
                        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'rule', %s) "
                        "ON CONFLICT (cited_case_uid, citing_case_uid, paragraph_number, relation) DO UPDATE SET "
                        "strength = EXCLUDED.strength, cue = EXCLUDED.cue, passage = EXCLUDED.passage, "
                        "method_version = EXCLUDED.method_version, checked_at = NOW()",
                        [case_uid, uid, verdict["relation"], verdict["strength"],
                         (verdict["cue"] or verdict["note"] or None), _flat(p["para_text"])[:2400],
                         p["paragraph_number"], p["page_number"], METHOD_VERSION])
            cur.execute(
                "INSERT INTO authority_treatment_checks (cited_case_uid, citing_case_uid, found, method_version) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (cited_case_uid, citing_case_uid) DO UPDATE SET "
                "found = EXCLUDED.found, method_version = EXCLUDED.method_version, checked_at = NOW()",
                [case_uid, uid, found, METHOD_VERSION])
            out["read"] += 1
            out["located"] += found > 0
            out["passages"] += found
    return out


def _status_line(counts: dict[str, int], as_of: str) -> str:
    negative = {k: counts[k] for k in GROUPS["negative"] if counts.get(k)}
    if not negative:
        return f"No identified contrary treatment found within the searched sources as of {as_of}. Review scope."
    words = ", ".join(f"{LABELS[k].lower()} in {n}" for k, n in negative.items())
    return (f"Later judgments in this corpus contain words of contrary treatment ({words}), as of {as_of}. "
            "Read each passage: the word may concern another authority cited in the same paragraph.")


def view(matter_uid: str, case_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """What has been read so far about how later judgments treat an authority."""
    matter, p = access.reader(matter_uid, who)
    meta = research_search.case_meta([case_uid]).get(case_uid)
    if meta is None:
        raise ContextError("not_found", "That judgment is not in the corpus on this deployment.", status=404)
    citing, dropped_impossible = _citing_screened(case_uid)
    checks = fetch_all("SELECT citing_case_uid, found, checked_at FROM authority_treatment_checks "
                       "WHERE cited_case_uid = %s AND method_version = %s", [case_uid, METHOD_VERSION])
    rows = fetch_all("SELECT citing_case_uid, relation, strength, cue, passage, paragraph_number, page_number, "
                     "method, checked_at FROM authority_treatments WHERE cited_case_uid = %s "
                     "AND method_version = %s ORDER BY checked_at DESC, id DESC", [case_uid, METHOD_VERSION])
    names = research_search.case_meta(sorted({r["citing_case_uid"] for r in rows}))
    counts: dict[str, int] = {}
    seen: set[tuple[str, str]] = set()
    groups: dict[str, list[dict[str, Any]]] = {g: [] for g in GROUPS}
    for r in rows:
        if (r["citing_case_uid"], r["relation"]) not in seen:
            seen.add((r["citing_case_uid"], r["relation"]))
            counts[r["relation"]] = counts.get(r["relation"], 0) + 1
        group = next(g for g, members in GROUPS.items() if r["relation"] in members)
        by = names.get(r["citing_case_uid"], {})
        if len(groups[group]) < 40:
            groups[group].append({
                "relation": r["relation"], "label": LABELS[r["relation"]], "strength": r["strength"],
                "cue": r["cue"], "category": "source_extraction", "method": r["method"],
                "citing": {"case_uid": r["citing_case_uid"], "title": by.get("title"), "year": by.get("year"),
                           "citation": by.get("citation"), "court": by.get("court")},
                "paragraph_number": r["paragraph_number"], "page_number": r["page_number"],
                "passage": r["passage"], "checked_at": r["checked_at"]})
    last = max((c["checked_at"] for c in checks), default=None)
    as_of = (last or datetime.now(timezone.utc)).strftime("%d %B %Y").lstrip("0")
    located = sum(1 for c in checks if c["found"])
    return to_jsonable({
        "case_uid": case_uid, "authority": meta,
        "status": "checked" if checks else "not_checked",
        # The specification's sentence. Never "good law".
        "status_line": _status_line(counts, as_of) if checks else
        "Treatment has not been checked yet. Nothing is known here about how later judgments treat this authority.",
        "counts": counts, "groups": groups,
        "scope": {"citing_judgments": len(citing), "read": len(checks), "citation_found_in_text": located,
                  "not_yet_read": max(0, len(citing) - len(checks)), "last_checked": last,
                  "method": "rule", "method_version": METHOD_VERSION},
        "caveats": [
            "Each finding is a word read near the authority's citation in a citing paragraph. Read the passage.",
            "Citation links in this corpus were made automatically. Where the citation is not in the citing "
            "judgment's text, nothing was concluded from that link.",
            "Only judgments in this corpus were read. A later decision of a court not held here is not reflected.",
            *([f"{dropped_impossible} citation links were left out because they name this judgment as cited by one "
               "handed down before it, which cannot be right."] if dropped_impossible else []),
        ],
        "coverage": coverage.build(["citation_treatment"]),
        "may_check": access.may_edit(matter, p),
    })


def check(matter_uid: str, case_uid: str, *, question_uid: str | None = None, limit: int = READ_PER_CHECK,
          who: Principal | None = None) -> dict[str, Any]:
    """Read more of the judgments that cite an authority, for a matter. The
    reading is kept for everyone; that this matter checked, and when, is kept
    for the matter."""
    matter, p = access.writer(matter_uid, who)
    question_id = research_search._question_id(matter, question_uid)
    done = read(case_uid, limit=limit)
    block = coverage.build(["citation_treatment"])
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, ranking_version, result_ids, result, status, created_by_user_id, finished_at) "
            "VALUES (%s, %s, %s, 'treatment', %s, %s, %s, %s, %s, %s, %s, 'complete', %s, NOW()) "
            "RETURNING id, run_uid::text AS run_uid",
            [matter.org_id, matter.id, question_id, case_uid, as_jsonb({"method": "rule"}),
             as_jsonb({"case_uid": case_uid, "limit": limit}), as_jsonb(block), METHOD_VERSION,
             as_jsonb([case_uid]), as_jsonb(done), p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "treatment_checked", question_id=question_id, run_id=made["id"],
                      case_uid=case_uid, detail=done)
        # What the matter saved about this authority now says its treatment was checked.
        cur.execute(
            "UPDATE matter_research_items SET verification = jsonb_set(jsonb_set(COALESCE(verification, '{}'::jsonb), "
            "'{parts,treatment}', '\"checked\"'::jsonb, true), '{treatment_checked_at}', to_jsonb(NOW()::text), true), "
            "updated_at = NOW() WHERE matter_id = %s AND case_uid = %s AND kind IN ('authority', 'passage') "
            "AND verification ? 'parts'", [matter.id, case_uid])
    return {**view(matter_uid, case_uid, who=p), "run_uid": made["run_uid"], "this_check": done}


def network(matter_uid: str, case_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Who cites an authority and what it cites, in groups a lawyer can use."""
    _matter, _p = access.reader(matter_uid, who)
    meta = research_search.case_meta([case_uid]).get(case_uid)
    if meta is None:
        raise ContextError("not_found", "That judgment is not in the corpus on this deployment.", status=404)
    citing, dropped_impossible = _citing_screened(case_uid)
    # The mirror of the screen in `_citing_screened`: this judgment cannot cite
    # one handed down after it. Both halves are screened or the two totals stop
    # agreeing, which is what the intel suite's `total == citing_judgments`
    # assertion is there to catch.
    this_year = _year_of(case_uid)
    cites_rows = fetch_all(
        "SELECT r.target_case_uid AS uid, r.resolution_status, max(t.judgment_year) AS year "
        "FROM case_relationships r LEFT JOIN legal_cases t ON t.case_uid = r.target_case_uid "
        "WHERE r.source_case_uid = %s "
        "AND r.target_case_uid IS NOT NULL AND r.resolution_status = ANY(%s) AND r.target_case_uid <> %s "
        "GROUP BY 1, 2", [case_uid, list(_RESOLVED), case_uid])
    cites = ([c for c in cites_rows if this_year is None or c["year"] is None or c["year"] <= this_year]
             if this_year is not None else cites_rows)
    dropped_impossible += len(cites_rows) - len(cites)
    outside = fetch_one("SELECT count(*) AS n FROM case_relationships WHERE source_case_uid = %s "
                        "AND resolution_status NOT IN ('resolved', 'resolved_fuzzy')", [case_uid])["n"]
    uids = [c["uid"] for c in citing]
    relations = {}
    for r in fetch_all("SELECT citing_case_uid, relation, strength FROM authority_treatments WHERE cited_case_uid = %s",
                       [case_uid]):
        relations.setdefault(r["citing_case_uid"], set()).add(r["relation"])
    weight = research_search.cited_by(uids[:400])
    names = research_search.case_meta(uids[:400] + [c["uid"] for c in cites][:200])

    def card(uid: str) -> dict[str, Any]:
        m = names.get(uid, {})
        return {"case_uid": uid, "title": m.get("title"), "year": m.get("year"), "citation": m.get("citation"),
                "court": m.get("court"), "cited_by": weight.get(uid, 0),
                "treatment": sorted(relations.get(uid, set()))}

    cards = [card(u) for u in uids[:400]]
    now = datetime.now().year
    grouped: dict[str, list[dict[str, Any]]] = {
        "negative_treatment": [c for c in cards if set(c["treatment"]) & set(GROUPS["negative"])],
        "positive_treatment": [c for c in cards if set(c["treatment"]) & set(GROUPS["positive"])],
        "recent": [c for c in cards if (c["year"] or 0) >= now - 5],
        "influential": sorted((c for c in cards if c["cited_by"] >= 5), key=lambda c: -c["cited_by"]),
    }
    read_count = fetch_one("SELECT count(*) AS n FROM authority_treatment_checks WHERE cited_case_uid = %s",
                           [case_uid])["n"]
    return to_jsonable({
        "case_uid": case_uid, "authority": meta,
        "cited_by": {"total": len(citing), "groups": {k: v[:20] for k, v in grouped.items()},
                     "group_totals": {k: len(v) for k, v in grouped.items()}, "treatment_read_for": int(read_count)},
        "cites": {"in_corpus": [card(c["uid"]) for c in cites][:60], "in_corpus_total": len(cites),
                  "not_in_corpus": int(outside)},
        "caveats": [
            "Citation links in this corpus were resolved automatically, and some are wrong. Open a judgment to "
            "confirm that it cites this one.",
            "A judgment is in a treatment group only where its own paragraph was read and the word found.",
            f"{int(outside)} of this judgment's citations are to decisions not in this corpus, or could not be "
            "matched to one." if outside else "Every citation of this judgment was matched to a judgment in the corpus.",
            *([f"{dropped_impossible} links were left out because the dates make them impossible — one judgment "
               "cannot cite another handed down after it."] if dropped_impossible else []),
        ],
        "coverage": coverage.build(["supreme_court_judgments", "citation_treatment"]),
    })
