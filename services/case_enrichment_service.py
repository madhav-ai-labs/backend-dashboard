"""Which Research analyses a case has — read from the Research Archive.

This module used to read and write `llm_case_enrichments`, and three things
about it were wrong at once:

* its writer targeted `ON CONFLICT (case_uid, enrichment_type, model_name,
  prompt_version)`, which matches no constraint on that table — the real key is
  `(case_id, enrichment_type, prompt_version)` — so it could only ever raise;
* the rows it did describe were `local-placeholder` text stored as `active` at
  confidence 0.40, i.e. a generated-looking analysis that no model produced;
* its tab keys (`key_facts`, `weaknesses`, `citation_analysis`…) matched none of
  the nine preset ids the Research screen actually uses.

The Research Archive (`research_analyses`, via `research/archive.py`) is now the
one place analyses live, keyed by the real preset ids. This keeps the function
the case viewer's payload already calls, answering from there.
"""
from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.db import table_exists


def enrichments_status(case_uid: str) -> dict[str, Any]:
    """Per-preset archive state for the case viewer. No model is called."""
    from Backend.research.presets import PRESET_IDS

    base = {
        "case_uid": case_uid,
        "llm_enabled": get_settings().enable_llm,
        "available": {pid: False for pid in PRESET_IDS},
        "missing": list(PRESET_IDS),
        "items": {pid: None for pid in PRESET_IDS},
    }
    if not table_exists("research_analyses"):
        return base

    from Backend.research import archive, source_version

    source = source_version.current_source_version(case_uid)
    if source is None:
        return base
    summary = archive.summary(case_uid, source)
    items = {p["preset"]: p for p in summary["presets"]}
    available = {pid: items.get(pid, {}).get("state") in ("current", "stale", "critical") for pid in PRESET_IDS}
    return {
        **base,
        "available": available,
        "missing": [pid for pid, ok in available.items() if not ok],
        "items": items,
    }
