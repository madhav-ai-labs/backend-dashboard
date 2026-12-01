"""The control register is complete, and everything it points at exists.

    python Backend/scratchpad/compliance_check.py

A register that says "implemented, see `x.py`, proved by `y_check.py`" is worth
exactly as much as those two files being there. This checks that, for every one
of the risk register's controls:

* it has exactly one entry, classified with one of the register's six words
  and in one of five states;
* every file an entry names as its control exists, and every suite it names
  exists and is a check suite;
* the generated register is up to date with its rules (and with the risk
  register itself, when that file is in the workspace);
* every register id a check suite says it covers is a real id;
* the data map covers every table the schema defines, and the other records
  the register's entries point at are present and well formed.

It reads files and one read-only query's worth of nothing: no database.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from authz_fixture import Suite  # noqa: E402

s = Suite("compliance records")
BACKEND = Path(__file__).resolve().parents[1]
WORKSPACE = BACKEND.parent
COMPLIANCE = BACKEND / "compliance"
PY = sys.executable

try:
    sys.path.insert(0, str(COMPLIANCE / "tools"))
    import build_register  # noqa: E402

    document = json.loads((COMPLIANCE / "controls.json").read_text(encoding="utf-8"))
    controls = document["controls"]
    by_id = {c["id"]: c for c in controls}

    s.section("every control has one entry")
    s.check("the register holds several hundred controls", len(controls) > 700, len(controls))
    s.check("no id appears twice", len(by_id) == len(controls))
    s.check("every classification is one of the register's six",
            {c["classification"] for c in controls} <= set(build_register.CLASSIFICATIONS))
    s.check("every state is one of the five", {c["state"] for c in controls} <= set(build_register.STATES))
    s.check("every entry says something", not [c["id"] for c in controls if len(c["note"]) < 12
                                               or c["note"] == build_register.PLACEHOLDER])
    s.check("every implemented control points at code", not [c["id"] for c in controls
                                                             if c["state"] == "implemented" and not c["control"]])
    s.check("every gap and every outside item has an owner, even if that is 'unassigned'",
            not [c["id"] for c in controls if c["state"] in ("gap", "not_in_repo") and not c["owner"]])
    s.check("a control that is not applicable is classified as such, or says when it would apply", not [
        c["id"] for c in controls if c["state"] == "not_applicable"
        and c["classification"] not in ("NOT CURRENTLY APPLICABLE", "CONDITIONAL", "CONTRACTUAL", "DRAFT-WATCH")])

    s.section("everything an entry points at exists")
    missing_controls = sorted({f"{c['id']}: {p}" for c in controls for p in c["control"] if not (WORKSPACE / p).exists()})
    s.check("every control path is a real file", not missing_controls, missing_controls[:8])
    missing_suites = sorted({f"{c['id']}: {p}" for c in controls for p in c["suite"] if not (WORKSPACE / p).exists()})
    s.check("every suite path is a real file", not missing_suites, missing_suites[:8])
    not_suites = sorted({p for c in controls for p in c["suite"]
                         if not re.search(r"(_check\.py|-check\.mjs)$", p)})
    s.check("every suite named is a check suite", not not_suites, not_suites[:8])
    named = {p for c in controls for p in c["suite"] if p.startswith("Backend/")}
    s.check("the suites written for this register are all cited by it", {
        f"Backend/scratchpad/{n}_check.py" for n in ("web_hardening", "upload_safety", "deletion_graph",
                                                     "citation_verifier", "prompt_safety", "logging", "access_controls",
                                                     "policies", "draft_conflict", "html_safety", "compliance")} <= named,
            sorted(named)[:4])

    s.section("the generated files are current")
    done = subprocess.run([PY, str(COMPLIANCE / "tools" / "build_register.py"), "--check"], capture_output=True,
                          text=True, timeout=120)
    if build_register.REGISTER.exists():
        s.check("controls.json and CONTROL_REGISTER.md match the rules and the risk register", done.returncode == 0,
                (done.stdout + done.stderr).strip()[-300:])
        parsed = {c["id"] for c in build_register.parse_register(build_register.REGISTER.read_text(encoding="utf-8"))}
        s.check("every id in the risk register is in the control register, and no other", parsed == set(by_id),
                sorted(parsed ^ set(by_id))[:8])
    else:
        # The register file is gone, so the generator rebuilds from the
        # extraction `controls.json` keeps of it. That still runs, but it is
        # only as good as the last build that read the file. These three checks
        # are what stop that being quietly forgotten: the outputs must be
        # current, the document must say the file was missing, and the cached
        # extraction must still cover exactly the controls on record. Green
        # here means "consistent, and honest about it" - never "verified".
        s.check("controls.json and CONTROL_REGISTER.md match the rules and the cached extraction",
                done.returncode == 0, (done.stdout + done.stderr).strip()[-300:])
        register_md = (COMPLIANCE / "CONTROL_REGISTER.md").read_text(encoding="utf-8")
        s.check("the control register says the risk register file was absent",
                "The register file was not present" in register_md)
        cached = build_register.cached_extraction()
        cached_ids = {c["id"] for c in cached[0]} if cached else set()
        s.check("the cached extraction still covers every control on record, and no other",
                cached_ids == set(by_id), sorted(cached_ids ^ set(by_id))[:8])
    rules = json.loads((COMPLIANCE / "rules.json").read_text(encoding="utf-8"))["rules"]
    overrides = json.loads((COMPLIANCE / "overrides.json").read_text(encoding="utf-8"))["overrides"]
    s.check("every section has a rule and every override names a real control",
            {i.split("-")[0] for i in by_id} <= set(rules) and set(overrides) <= set(by_id),
            sorted(set(overrides) - set(by_id))[:6])

    s.section("a suite that says it covers a control names a real one")
    cite, span = re.compile(r"\b([A-Z]{2,8}-\d{3})\b"), re.compile(r"\b([A-Z]{2,8})-(\d{3})\.\.(\d{3})\b")
    wrong = []
    suites = list((BACKEND / "scratchpad").glob("*_check.py")) + list((WORKSPACE / "Frontend" / "scratchpad").glob("*-check.mjs"))
    citing = 0
    for path in suites:
        head = path.read_text(encoding="utf-8")[:3000]
        if "Risk register:" not in head:
            continue
        citing += 1
        line = re.split(r'"""|\*/', head[head.index("Risk register:"):])[0]
        cited = set(cite.findall(line))
        for prefix, first, last in span.findall(line):
            cited |= {f"{prefix}-{n:03d}" for n in range(int(first), int(last) + 1)}
        wrong += [f"{path.name}: {c}" for c in sorted(cited) if c not in by_id]
    s.check("several suites cite the register", citing >= 10, citing)
    s.check("none cites an id that does not exist", not wrong, wrong[:8])

    s.section("the records the register points at")
    data_map = json.loads((COMPLIANCE / "data_map.json").read_text(encoding="utf-8"))["stores"]
    mapped = {row["store"] for row in data_map}
    defined = set()
    for sql in (BACKEND / "schema").glob("*.sql"):
        defined |= set(re.findall(r"CREATE TABLE IF NOT EXISTS ([a-z_0-9]+)", sql.read_text(encoding="utf-8")))
    s.check("the schema defines the tables this checks against", len(defined) >= 70, len(defined))
    s.check("every table the schema defines is in the data map", defined <= mapped, sorted(defined - mapped)[:8])
    fields = {"store", "kind", "owner", "category", "purpose", "personal_data", "client_confidential", "retention",
              "deletion"}
    s.check("every store says what it is for, how long it is kept and how it is removed",
            all(fields <= set(row) and row["purpose"] and row["retention"] and row["deletion"] for row in data_map))
    s.check("the stores that are not tables are there too (files, logs, browser, backups)",
            {"files", "logs", "browser", "backup", "memory"} <= {row["kind"] for row in data_map})
    processors = json.loads((COMPLIANCE / "processors.json").read_text(encoding="utf-8"))["processors"]
    s.check("every outside service the settings can name is a listed processor", all(
        any(key in p["configured_by"] for p in processors)
        for key in ("OLLAMA_URL", "LLM_FALLBACK_URL", "SMTP_HOST", "RAZORPAY_KEY_ID", "MEMORY_BACKEND_URL",
                    "EMBEDDING_MODEL")))
    s.check("…each with what it receives and whether it trains on it",
            all(p.get("receives") and p.get("trains_on_data") and p.get("due_diligence") for p in processors))
    documents = ["README.md", "retention_matrix.md", "claims_register.md", "regulatory_watch.md", "corpus_sources.md",
                 "model_licences.md", "feature_review_template.md", "definition_of_done.md", "incident/RUNBOOK.md",
                 "incident/playbooks.md", "policies/README.md", "sbom/LICENCES.md", "sbom/backend.cdx.json",
                 "sbom/frontend.cdx.json"]
    absent = [d for d in documents if not (COMPLIANCE / d).is_file() or (COMPLIANCE / d).stat().st_size < 200]
    s.check("every record is present and not empty", not absent, absent)
    for name in ("backend", "frontend"):
        bom = json.loads((COMPLIANCE / "sbom" / f"{name}.cdx.json").read_text(encoding="utf-8"))
        s.check(f"the {name} bill of materials lists its packages with a version and a licence",
                bom.get("bomFormat") == "CycloneDX" and len(bom["components"]) > 20
                and all(c.get("version") and c.get("licenses") for c in bom["components"]), len(bom["components"]))
    lock = (BACKEND / "requirements.lock").read_text(encoding="utf-8")
    s.check("the lock file pins exact versions", len(re.findall(r"^[A-Za-z0-9_.\-]+==[^\s]+$", lock, flags=re.M)) > 30
            and ">=" not in lock)
    playbooks = (COMPLIANCE / "incident" / "playbooks.md").read_text(encoding="utf-8").lower()
    s.check("the five playbooks the register names are written", all(
        name in playbooks for name in ("cross-tenant", "model", "exposed", "stolen", "malicious")))
    runbook = (COMPLIANCE / "incident" / "RUNBOOK.md").read_text(encoding="utf-8")
    s.check("the runbook defines every severity level", all(f"SEV-{n}" in runbook for n in range(5)))
    s.check("…and does not pretend an owner has been named", "UNASSIGNED" in runbook)
    # Notices.
    #
    # This used to assert `published: false` in every file — a blanket ban. It
    # was the right tripwire for a repository whose notices were all empty
    # stubs, and the wrong one the moment counsel supplies text: it made
    # publishing an approved notice *fail the compliance suite*, which would
    # teach somebody to edit this line in a hurry.
    #
    # What the ban was actually protecting is still protected, more precisely:
    # a notice may be published only when it is **complete**, and a notice that
    # is not published must be **empty**. The second half matters most — it is
    # what stops half-written legal text sitting in the repository behind a
    # `false` that somebody later flips without reading.
    from Backend.policies import service as notices  # noqa: E402

    parsed = notices.catalogue()
    s.check("every notice file parses", len(parsed) >= 2, [p["key"] for p in parsed])

    incomplete = [
        p["key"] for p in parsed
        if p["published"] and not (p["version"] and p["effective_from"] and len(p["body"]) > 200)
    ]
    s.check("a notice is published only when it is complete "
            "(a version, an effective date, and a real body)", incomplete == [], incomplete)

    drafting = [p["key"] for p in parsed if not p["published"] and p["body"]]
    s.check("…and an unpublished notice carries no half-written text", drafting == [], drafting)

    # Said out loud rather than implied, so the state is in the suite's output
    # on the day it changes.
    live = sorted(f"{p['key']}@{p['version']}" for p in parsed if p["published"])
    s.check("the published notices are named here, whatever they are", True, live or "none published")
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish()
