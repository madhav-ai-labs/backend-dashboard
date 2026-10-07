"""Two editors, one draft: the second save does not silently win.

    python Backend/scratchpad/draft_conflict_check.py

A draft open in two tabs — or by two people — used to be last-writer-wins: the
autosave of whichever was typing replaced the other's work with no sign that
anything had happened. A save now names the version of the text it was made
from, and is refused if the stored text has moved on.

Risk register: DBX-005, DBX-006. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.db import fetch_one

s = Suite("draft edit conflicts")
fx = Fixture()
api = Api()


def stored(artifact_id: int) -> str:
    return fetch_one("SELECT content FROM workspace_artifacts WHERE id = %s", [artifact_id])["content"]


try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    firm = fx.firm("Chambers Editing", owner=alice)
    fx.member(firm, bob, "senior_lawyer")
    matter = fx.matter(firm, alice, "Shared draft")
    fx.assign(firm, matter, bob, "drafter")
    art = fx.artifact(firm, alice, matter=matter, content="<p>The applicant seeks bail.</p>")
    tab_one, tab_two, colleague = api.as_user(alice, firm), api.as_user(alice, firm), api.as_user(bob, firm)
    path = f"/artifacts/{art.uid}"

    s.section("the version an editor saves against")
    opened = tab_one.get(path).json()
    v1 = opened.get("content_version")
    s.check("opening a draft returns the version of its text", isinstance(v1, str) and len(v1) >= 8, v1)
    s.check("…the same for everyone who opens it", tab_two.get(path).json()["content_version"] == v1
            and colleague.get(path).json()["content_version"] == v1)

    s.section("the first save wins; the second is told")
    r = tab_one.patch(path, json={"content": "<p>The applicant seeks regular bail.</p>", "metadata": {},
                                  "base_version": v1})
    v2 = r.json().get("content_version")
    s.check("a save from the version it opened is accepted", r.status_code == 200 and v2 and v2 != v1, r.text[:160])
    r = tab_two.patch(path, json={"content": "<p>The applicant seeks anticipatory bail.</p>", "metadata": {},
                                  "base_version": v1})
    detail = r.json().get("detail") or {}
    s.check("a save from the old version is refused as a conflict", r.status_code == 409
            and detail.get("code") == "edit_conflict", r.text[:200])
    s.check("…naming the version that is there now", detail.get("current_version") == v2, detail)
    s.check("…and the first editor's text is intact", "regular bail" in stored(art.id))
    r = colleague.patch(path, json={"content": "<p>Bob's version.</p>", "metadata": {}, "base_version": v1})
    s.check("a colleague's stale save is refused the same way", r.status_code == 409 and "regular bail" in stored(art.id))

    s.section("resolving it")
    latest = tab_two.get(path).json()
    s.check("reloading gives the current text and version", latest["content_version"] == v2
            and "regular bail" in latest["content"])
    r = tab_two.patch(path, json={"content": "<p>The applicant seeks regular bail on parity.</p>", "metadata": {},
                                  "base_version": v2})
    v3 = r.json().get("content_version")
    s.check("a save from the reloaded version goes through", r.status_code == 200 and v3 not in (v1, v2))
    r = tab_one.patch(path, json={"content": "<p>Tab one, deliberately overwriting.</p>", "metadata": {}})
    s.check("a save with no version is unconditional — that is how 'keep mine' is said",
            r.status_code == 200 and "deliberately overwriting" in stored(art.id))
    s.check("…and what it replaced is kept as a restorable version", any(
        "on parity" in (v.get("content") or "") for v in fetch_one(
            "SELECT metadata FROM workspace_artifacts WHERE id = %s", [art.id])["metadata"].get("versions") or []))

    s.section("what is not a conflict")
    current = tab_one.get(path).json()["content_version"]
    r = tab_two.patch(path, json={"title": "Renamed while stale", "base_version": v1})
    s.check("renaming does not touch the text, so a stale version does not matter", r.status_code == 200
            and r.json()["title"] == "Renamed while stale" and r.json()["content_version"] == current, r.text[:160])
    same = stored(art.id)
    r = tab_one.patch(path, json={"content": same.replace("><", ">\n<") + "\n", "metadata": {}, "base_version": current})
    s.check("a save that only reflows whitespace keeps the same version", r.status_code == 200
            and r.json()["content_version"] == current)
    r = api.as_user(fx.user("Outsider")).patch(path, json={"content": "<p>x</p>", "base_version": current})
    s.check("someone who cannot open the draft learns nothing from the version check", r.status_code == 404)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
