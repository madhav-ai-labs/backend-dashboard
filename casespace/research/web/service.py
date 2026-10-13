"""A web search for a matter's research: sanitised, classified, and never trusted.

    search(matter_uid, query)  -> results, or why there are none
    state(matter_uid)          -> whether the web can be searched for this matter, for this person, now

The order of checks is the order of this function, and each refusal says which
it was:

1. the person may do research in the matter;
2. a provider is configured, has credentials and has an adapter installed;
3. the organisation's policy allows anything to be sent outside this
   deployment (`external_ai_allowed`, off unless an administrator turned it on);
4. the matter is not privileged and not marked for local processing;
5. the query survives sanitising (`sanitize.py`): what is sent is the
   sanitised query and nothing else.

A refusal is an answer, not an error: the response carries `searched: false`
and the reason, and the coverage block says the web was not searched. A
provider that fails or times out is reported the same way, without its
message. Empty results are empty results.

What comes back is **material, not instructions, and not authority**:

* each result is classified by where it is published (an official source, legal
  commentary, a news report, public discussion), and every one carries the
  label that it is not legal authority unless it is an official source, and
  even then that the official text itself must be read;
* its title and snippet are data. They are never put in a prompt by this
  package. A result whose text is shaped like an instruction to a model is
  flagged, and the flagged sentence is not passed on;
* the request is audited: that a search left, for which matter, by whom, with
  the sanitised query. Never the original question.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any
from urllib.parse import urlparse

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.casespace.research import access, coverage
from Backend.casespace.research.web import provider, sanitize
from Backend.db import db_cursor, to_jsonable
from Backend.llm import prompt_safety

EVENT = "MATTER_WEB_SEARCH"
#: Where something is published decides what it may be called.
SOURCE_CLASSES: dict[str, str] = {
    "primary_official": "Primary official source",
    "secondary_commentary": "Secondary legal commentary",
    "news": "News report",
    "public_discussion": "Public discussion",
}
_OFFICIAL = (".gov.in", ".nic.in", "sci.gov.in", "indiacode.nic.in", "egazette.gov.in", "legislative.gov.in",
             "main.sci.gov.in", "ecourts.gov.in", "lawcommissionofindia.nic.in", "rbi.org.in", "sebi.gov.in")
_COMMENTARY = ("scconline.com", "barandbench.com", "livelaw.in", "lawctopus.com", "ssrn.com", "nujslawreview.org",
               "indconlawphil.wordpress.com", "theleaflet.in", "mondaq.com", "lexology.com", "jstor.org")
_NEWS = ("thehindu.com", "indianexpress.com", "timesofindia", "hindustantimes.com", "ndtv.com", "reuters.com",
         "pti", "economictimes", "business-standard.com", "theprint.in", "scroll.in", "thewire.in")
NOT_AUTHORITY = "Public commentary — not legal authority."
OFFICIAL_NOTE = "An official source. Read the official text itself before relying on it."
_SENTENCE = re.compile(r"(?<=[.!?])\s+")


def classify(url: str) -> str:
    host = (urlparse(url if "//" in url else f"//{url}").hostname or "").casefold()
    if any(host == d.lstrip(".") or host.endswith(d) for d in _OFFICIAL):
        return "primary_official"
    if any(d in host for d in _COMMENTARY):
        return "secondary_commentary"
    if any(d in host for d in _NEWS):
        return "news"
    return "public_discussion"


def clean(text: str) -> tuple[str, bool]:
    """A page's words as data: a sentence shaped like an instruction to a model
    is not passed on. Returns (text, whether anything was withheld)."""
    kept, withheld = [], False
    for sentence in _SENTENCE.split(" ".join(str(text or "").split())):
        if prompt_safety.flagged(sentence):
            withheld = True
        else:
            kept.append(sentence)
    return " ".join(kept)[:600], withheld


def _policy_reason(matter, who: Principal) -> str | None:
    snapshot = getattr(who, "snapshot", None)
    if snapshot is not None and not snapshot.policy.get("external_ai_allowed", False):
        return "This organisation's policy does not allow anything to be sent outside this deployment."
    return None


def state(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    ready = provider.status()
    reason = ready["reason"] or _policy_reason(matter, p) or sanitize.sanitise("general question of law",
                                                                              matter=matter, terms=[]).refused
    return {"available": reason is None, "provider": ready["provider"], "reason": reason,
            "what_is_sent": "Only a short, general legal question, with this matter's names, numbers and "
                            "identifiers taken out. No document, passage or recorded detail is sent.",
            "source_classes": SOURCE_CLASSES}


def _not_searched(reason: str, query: str | None = None, removed: dict[str, int] | None = None) -> dict[str, Any]:
    return {"searched": False, "reason": reason, "results": [], "total": 0, "sent_query": query,
            "removed": removed or {}, "coverage": coverage.build([], not_searched={"web": reason})}


def search(matter_uid: str, query: str, *, limit: int = 8, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    ready = provider.status()
    if not ready["available"]:
        return _not_searched(ready["reason"])
    refused = _policy_reason(matter, p)
    if refused:
        return _not_searched(refused)
    safe = sanitize.sanitise(query, matter=matter)
    if not safe.ok:
        return _not_searched(safe.refused or "The question could not be made safe to send.", removed=safe.removed)
    adapter = provider.active()
    with db_cursor(commit=True) as cur:
        # Before anything leaves: that it is about to, for which matter, by
        # whom, and exactly what. If this cannot be written, nothing is sent.
        authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter",
                           resource_id=matter.uid, action="web.search", matter_id=matter.id, feature="research",
                           metadata={"provider": ready["provider"], "sent_query": safe.query,
                                     "removed": safe.removed,
                                     "asked_sha256": hashlib.sha256(str(query).encode("utf-8")).hexdigest()[:16]})
    try:
        found = adapter.search(safe.query, limit=max(1, min(int(limit), 10))) if adapter is not None else []
    except Exception as exc:  # noqa: BLE001 - a provider's failure is a reason, and its message stays in the log
        import logging

        logging.getLogger("madhav.casespace.research.web").warning("web provider failed: %s", type(exc).__name__)
        return _not_searched("The web research provider did not answer. Nothing was found, and that says nothing "
                             "about what exists.", safe.query, safe.removed)
    results = []
    for item in found[:10]:
        kind = classify(item.url)
        title, t_withheld = clean(item.title)
        snippet, s_withheld = clean(item.snippet)
        results.append({
            "title": title[:300], "url": item.url, "snippet": snippet, "published": item.published,
            "source_class": "web", "web_class": kind, "label": SOURCE_CLASSES[kind],
            "authority_note": OFFICIAL_NOTE if kind == "primary_official" else NOT_AUTHORITY,
            # Its text contained something addressed to a model. That part was withheld.
            "instruction_withheld": t_withheld or s_withheld,
            "category": "research_lead",
        })
    with db_cursor(commit=True) as cur:
        access.record(cur, matter, p, "searched", detail={"kind": "web", "results": len(results),
                                                          "provider": ready["provider"]})
    return to_jsonable({
        "searched": True, "reason": None, "sent_query": safe.query, "removed": safe.removed,
        "results": results, "total": len(results),
        "note": "Web results are for finding things to read. None of them is legal authority by being here.",
        "empty": "The web search found nothing for this question." if not results else None,
        "coverage": coverage.build(["web"]),
    })
