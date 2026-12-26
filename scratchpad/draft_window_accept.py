"""Report 3's own acceptance test for M1, on the matter it was reported from.

    "Accept when: the bail draft inside the matter names the client, and
     Ollama's log shows no 'truncating input prompt'."

Needs a running Ollama and takes a minute or two, so it is NOT a `*_check.py`
and is not part of the battery. `context_budget_check.py` asserts the mechanism
without a model; this asks the model.

## What it reports without writing anything

The window now sent, the prompt budget that leaves for each style, and every
prompt Ollama has cut so far, with the worst. This is enough to see the first
half of the fix.

## Why the second half needs `--write`

⚠️ **The matter's content reaches a prompt only inside a job.**
`casespace/draft_context.apply` returns `reason="outside_job"` otherwise, and
that is deliberate -- routing for a matter's content is decided and recorded
per job. So calling the prompt builder from here gives an EMPTY matter block,
and an empty block is not a defect. It also means `apply` is what fills the
request's blank slots from recorded facts, so a prompt rebuilt out here would
miss the party name for a second reason as well. Neither can be reproduced
faithfully without the job.

Driving the real route is therefore the only faithful test, and it **saves a
draft** in the matter. That makes it yours to run, like every other script here
that writes. With `--write` it posts to `/drafting/generate` as the matter's
own owner, reads the draft that comes back, and then removes the draft and the
session it made, printing both. Without it, nothing is created.

    Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/draft_window_accept.py
    Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/draft_window_accept.py --write
    ... --matter <uid>     pick a matter; the default is the one with the most recorded facts
"""
from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, ".")

from Backend.db import execute, fetch_all, fetch_one, init_pool      # noqa: E402
from Backend.llm import budget                                      # noqa: E402

OLLAMA_LOG = Path(os.environ.get("LOCALAPPDATA", "")) / "Ollama" / "server.log"
TRUNCATION = re.compile(r"truncating input prompt.*?limit=(\d+) prompt=(\d+).*?new=(\d+)")

PLACEHOLDERS = ("[NAME]", "[PETITIONER", "[APPLICANT", "[CLIENT", "[PARTY", "[ACCUSED")


def log_truncations() -> list[tuple[int, int, int]]:
    """(limit, prompt, new) for every prompt Ollama has reported cutting."""
    if not OLLAMA_LOG.exists():
        return []
    text = OLLAMA_LOG.read_text(encoding="utf-8", errors="replace")
    return [(int(a), int(b), int(c)) for a, b, c in TRUNCATION.findall(text)]


def exact_prompt_tokens(text: str) -> int:
    """What the model reports it read for exactly this text.

    `num_predict: 1` buys the number for one token of generation -- the trick
    `token_calibration.py` uses, here on a real prompt.
    """
    from Backend.config import get_settings

    s = get_settings()
    body = json.dumps({"model": s.ollama_model,
                       "messages": [{"role": "user", "content": text}],
                       "stream": False, "think": False,
                       "options": {"num_predict": 1, "temperature": 0,
                                   "num_ctx": int(getattr(s, "llm_num_ctx", 8192) or 8192)}}).encode()
    req = urllib.request.Request(f"{s.ollama_url.rstrip('/')}/api/chat", data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as resp:
        return int(json.loads(resp.read()).get("prompt_eval_count") or 0)


def pick_matter(uid: str | None) -> dict:
    if uid:
        row = fetch_one("SELECT id, matter_uid::text, title, organization_id, created_by_user_id "
                        "FROM workspace_matters WHERE matter_uid::text = %s", [uid])
    else:
        row = fetch_one("""SELECT m.id, m.matter_uid::text, m.title, m.organization_id, m.created_by_user_id
                           FROM workspace_matters m
                           ORDER BY (SELECT count(*) FROM matter_facts f WHERE f.matter_id = m.id) DESC,
                                    m.created_at DESC
                           LIMIT 1""")
    if row is None:
        raise SystemExit("No matter to draft in.")
    return dict(row)


def recorded_party(matter_id: int) -> str | None:
    row = fetch_one("""SELECT name FROM matter_entities
                       WHERE matter_id = %s AND kind = 'person' AND status <> 'rejected'
                         AND (roles)::text ILIKE ANY (ARRAY['%%accused%%', '%%applicant%%', '%%petitioner%%'])
                       ORDER BY char_length(name) LIMIT 1""", [matter_id])
    return str(row["name"]) if row and row["name"] else None


def report_window() -> int:
    from Backend.config import get_settings
    from Backend.llm import adapter

    s = get_settings()
    window = int(getattr(s, "llm_num_ctx", 0) or 0)
    print(f"num_ctx now sent: {window or 'NOT SET -- the runtime will apply its own 4,096'}")
    if window:
        print("  prompt budget it leaves, by style:")
        for style in ("drafting", "brief", "research", "case_analysis"):
            reserve = adapter._num_predict(s, adapter._preset(style), None)
            print(f"    {style:<16} generation {reserve:>5,}   prompt {budget.prompt_budget(window, reserve):>6,}")
    return window


def main() -> int:
    uid = sys.argv[sys.argv.index("--matter") + 1] if "--matter" in sys.argv else None
    write = "--write" in sys.argv
    init_pool()
    matter = pick_matter(uid)
    counts = fetch_one("""SELECT (SELECT count(*) FROM matter_facts f WHERE f.matter_id = %(id)s) AS facts,
                                 (SELECT count(*) FROM matter_entities e WHERE e.matter_id = %(id)s) AS people,
                                 (SELECT count(*) FROM matter_records r WHERE r.matter_id = %(id)s) AS records""",
                       {"id": matter["id"]})

    print(f"matter   {matter['title']!r}  ({matter['matter_uid']})")
    print(f"holding  {counts['facts']} recorded facts, {counts['people']} people, "
          f"{counts['records']} records\n")

    before = log_truncations()
    if before:
        worst = max(before, key=lambda t: t[1])
        print(f"Ollama has cut {len(before)} prompts in this log; the worst read "
              f"{worst[1]:,} tokens as {worst[2]:,} against a limit of {worst[0]:,}")
    else:
        print("Ollama's log records no cut prompt.")
    print()
    window = report_window()

    if not write:
        print("\n" + "-" * 70)
        print("Stopping here, because the rest writes a draft in this matter.")
        print("The matter's content only reaches a prompt inside a job, so the only")
        print("faithful test is the real route. Re-run with --write to take it:")
        print(f"\n  Backend\\.venv\\Scripts\\python.exe Backend/scratchpad/draft_window_accept.py "
              f"--write --matter {matter['matter_uid']}\n")
        print("It removes the draft and the session it creates, and says what it removed.")
        return 0

    # ---- the real route ----------------------------------------------------
    from fastapi.testclient import TestClient

    from Backend.auth.sessions import create_session, revoke_session
    from Backend.main import app

    token, session = create_session(int(matter["created_by_user_id"]), int(matter["organization_id"]),
                                    user_agent="draft-window-accept")
    client = TestClient(app, raise_server_exceptions=False)
    client.cookies.set("madhav_session", token)
    org = fetch_one("SELECT org_uid::text FROM organizations WHERE id = %s", [matter["organization_id"]])
    client.cookies.set("madhav_context", org["org_uid"])

    created: list[str] = []
    try:
        print("\n--- asking the real route for a bail application ---")
        started = time.monotonic()
        response = client.post("/drafting/generate", json={
            "draft_type": "bail_application",
            "title": "Statutory bail (window acceptance test)",
            "use_evidence": True,
            "matter_uid": matter["matter_uid"],
            "instructions": ("Draft an application for statutory bail on the ground that the final "
                             "report was filed without the chemical analysis report. Use the matter's "
                             "own record for every party name, the court and the case number."),
        })
        took = time.monotonic() - started
        print(f"  HTTP {response.status_code} in {took:.0f}s")
        if response.status_code != 200:
            print(f"  body: {str(response.text)[:600]}")
            print("\n  A refusal naming the window is this fix working. Any other reason is a failure.")
            return 1

        payload = response.json()
        artifact = payload.get("artifact") or {}
        if artifact.get("artifact_uid"):
            created.append(str(artifact["artifact_uid"]))
        text = str(artifact.get("content") or payload.get("content") or "")
        context = payload.get("matter_context") or {}
        print(f"  draft of {len(text):,} characters")
        print(f"  matter context used: {context.get('used')}   "
              f"facts {context.get('facts')}   passages {context.get('passages')}")

        print("\n--- does the draft name the client? ---")
        left = [p for p in PLACEHOLDERS if p in text.upper()]
        print(f"  placeholders left: {left or 'none'}")
        party = recorded_party(matter["id"])
        named = False
        if party:
            first = party.split(",")[0].split()[0]
            named = first.lower() in text.lower()
            print(f"  the matter's recorded party: {party[:60]!r}")
            print(f"  that name is in the draft:    {named}")
        else:
            print("  the matter records no accused or applicant, so judge by the placeholders")

        after = log_truncations()
        fresh = after[len(before):]
        print("\n--- Ollama's log ---")
        print(f"  prompts cut during this run: {len(fresh)}")
        for limit, p, new in fresh:
            print(f"    limit={limit} prompt={p} new={new}   <- STILL BEING CUT")

        ok = not fresh and not left and (named or not party)
        print(f"\n{'ACCEPT' if ok else 'NOT ACCEPTED'} -- window {window}, "
              f"{len(fresh)} cut, placeholders {left or 'none'}")
        return 0 if ok else 1
    finally:
        for uid_ in created:
            rows = execute("DELETE FROM drafting_artifacts WHERE artifact_uid::text = %s RETURNING id",
                           [uid_], returning=True)
            print(f"  removed draft {uid_}: {len(rows or [])} row(s)")
        revoke_session(session["session_uid"] if isinstance(session, dict) else session)
        print("  revoked the session this test created")
        left_over = fetch_all("SELECT artifact_uid::text FROM drafting_artifacts WHERE title LIKE %s",
                              ["%window acceptance test%"])
        print(f"  drafts left behind by this test: {len(left_over)}")


if __name__ == "__main__":
    raise SystemExit(main())
