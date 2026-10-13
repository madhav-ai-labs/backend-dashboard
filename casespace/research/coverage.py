"""Coverage: what a piece of research looked at, and what it did not.

    build(searched=[...])  -> the block every research response carries

A research answer that does not say where it looked invites the reader to
assume it looked everywhere. This deployment's corpus is one court. So every
response from `casespace/research/` carries the same block: the sources that
were searched, the sources that were not and why, the bounds of the corpus,
and the moment it was true.

The list of sources is fixed here, with what each is. Whether a source is
available is asked of the deployment each time (`corpus()`, the web provider),
never assumed: when a High Court corpus or a search provider is added, the
block changes by itself.
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable

from Backend.db import fetch_all, fetch_one

#: What kind of thing a source is. Shown beside every result (Research
#: specification §10): a web page is never dressed as a judgment.
SOURCE_CLASSES: tuple[str, ...] = ("primary", "secondary", "current_awareness", "web", "matter")


@dataclass(frozen=True)
class Source:
    key: str
    label: str
    source_class: str
    #: Why it is not searched, when this deployment simply does not hold it.
    absent: str | None = None


SOURCES: dict[str, Source] = {s.key: s for s in (
    Source("supreme_court_judgments", "Supreme Court judgments", "primary"),
    Source("high_court_judgments", "High Court judgments", "primary",
           "High Court judgments are not in this deployment's corpus."),
    Source("tribunal_decisions", "Tribunal and other court decisions", "primary",
           "Tribunal and subordinate court decisions are not in this deployment's corpus."),
    Source("statute_text", "The text of statutes and rules", "primary",
           "This deployment holds judgments, not the text of statutes. A provision is found by the judgments "
           "that discuss it; its current wording must be read from an official source."),
    Source("amendment_history", "Amendments and commencement", "primary",
           "Amendment and commencement history is not held on this deployment."),
    Source("notifications", "Notifications, circulars and regulations", "primary",
           "Government notifications and circulars are not held on this deployment."),
    Source("secondary_commentary", "Commentary and academic writing", "secondary",
           "No licensed commentary is held on this deployment."),
    Source("citation_treatment", "How later judgments treat an authority", "primary"),
    Source("web", "The public web", "web"),
    Source("matter_documents", "This matter's own documents", "matter"),
)}

#: Sources a response names as not searched whenever it did not search them.
ALWAYS_REPORTED: tuple[str, ...] = ("high_court_judgments", "tribunal_decisions", "statute_text",
                                    "amendment_history", "notifications", "secondary_commentary", "web")

_cache: dict[str, Any] = {"at": 0.0, "value": None}
_TTL_S = 600.0


def corpus() -> dict[str, Any]:
    """The bounds of what can be searched here, read from the corpus itself."""
    now = time.monotonic()
    if _cache["value"] is not None and now - _cache["at"] < _TTL_S:
        return _cache["value"]
    row = fetch_one("SELECT count(*) AS n, min(judgment_year) AS year_from, max(judgment_year) AS year_to, "
                    "max(judgment_date) AS latest FROM legal_cases") or {}
    courts = fetch_all("SELECT court_name, count(*) AS n FROM legal_cases WHERE court_name IS NOT NULL "
                       "GROUP BY 1 ORDER BY n DESC LIMIT 12")
    value = {
        "judgments": int(row.get("n") or 0),
        "year_from": row.get("year_from"), "year_to": row.get("year_to"),
        "latest_judgment": row["latest"].isoformat() if row.get("latest") else None,
        "courts": [{"court": c["court_name"], "judgments": int(c["n"])} for c in courts],
    }
    _cache.update(at=now, value=value)
    return value


def clear_cache() -> None:
    _cache.update(at=0.0, value=None)


def _web_reason() -> str | None:
    """Why the web was not searched, or None if a provider is ready to be."""
    try:
        from Backend.casespace.research.web import provider

        state = provider.status()
    except Exception:  # noqa: BLE001 - the web layer is optional; its absence is a reason, not an error
        return "No web research provider is configured on this deployment."
    return None if state.get("available") else state.get("reason") or "Web research is not available."


def not_searched_reason(key: str) -> str | None:
    """Why a source cannot be searched on this deployment now, or None if it can."""
    source = SOURCES[key]
    if key == "web":
        return _web_reason()
    return source.absent


def build(searched: Iterable[str], *, incomplete: Iterable[dict[str, Any]] = (), notes: Iterable[str] = (),
          not_searched: dict[str, str] | None = None) -> dict[str, Any]:
    """The coverage block for one response.

    `searched` are the sources this response actually looked in. Everything in
    `ALWAYS_REPORTED` that is not among them is listed as not searched, with
    the deployment's reason, or the caller's (`not_searched`) when the reason
    is about this request ("not asked for", "the matter has no documents you
    may read"). `incomplete` are parts that were attempted and did not finish.
    """
    looked = [k for k in dict.fromkeys(searched) if k in SOURCES]
    bounds = corpus()
    reasons = dict(not_searched or {})
    missing = []
    for key in (*ALWAYS_REPORTED, *reasons):
        if key in looked or any(m["source"] == key for m in missing) or key not in SOURCES:
            continue
        reason = reasons.get(key) or not_searched_reason(key) or "Not searched for this request."
        missing.append({"source": key, "label": SOURCES[key].label, "source_class": SOURCES[key].source_class,
                        "reason": reason})
    limits = []
    courts = [c["court"] for c in bounds["courts"]]
    if "supreme_court_judgments" in looked or "citation_treatment" in looked:
        limits.append(
            f"The corpus is {bounds['judgments']:,} judgments of {', '.join(courts) or 'the courts held here'}, "
            f"{bounds['year_from']} to {bounds['year_to']}"
            + (f"; the most recent is dated {bounds['latest_judgment']}." if bounds.get("latest_judgment") else "."))
        limits.append("A judgment decided after that date, or by another court, will not appear here.")
    if "citation_treatment" in looked:
        limits.append("Treatment is read from citing judgments in this corpus only. A later judgment of a court "
                      "not held here may treat the authority differently.")
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "corpus": bounds,
        "searched": [{"source": k, "label": SOURCES[k].label, "source_class": SOURCES[k].source_class}
                     for k in looked],
        "not_searched": missing,
        "incomplete": list(incomplete),
        "limits": limits + [str(n) for n in notes],
    }
