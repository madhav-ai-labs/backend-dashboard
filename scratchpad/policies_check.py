"""A notice is a versioned file; acceptance is a row; nothing unpublished is shown.

    python Backend/scratchpad/policies_check.py

* As shipped, no notice is published, and every route behaves as if there were
  none: nothing to read, nothing to accept, registration asks for nothing.
* Once one is published: anyone can read it, a signed-in person can accept the
  version in force (and only that version), a new version asks again, and
  registration refuses to create an account without the required acceptances.

Risk register: DP-003, POLICY-001, POLICY-002. Self-cleaning; the suite's
notices live in a temporary folder, never in the repository's.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import shutil
import tempfile
from pathlib import Path

from authz_fixture import DOMAIN, Fixture, Suite, U
from authz_http import Api

from Backend.db import fetch_all, fetch_one
from Backend.policies import service

s = Suite("policies and acceptance")
fx = Fixture()
api = Api()
SHIPPED = service.POLICY_DIR
work = Path(tempfile.mkdtemp(prefix="madhav-policies-check-"))
TEXT = "## 1. Scope\n\nThese are the suite's terms. They are not anybody's real terms."


def write(key: str, *, version: str = "2026-01-01", published: bool = True, requires: bool = True,
          body: str = TEXT, title: str | None = None) -> None:
    (work / f"{key}.md").write_text(
        f"---\nkey: {key}\ntitle: {title or key.title()}\nversion: \"{version}\"\n"
        f"published: {'true' if published else 'false'}\nrequires_acceptance: {'true' if requires else 'false'}\n"
        f"effective_from: {version}\n---\n{body}\n", encoding="utf-8")


def adopt(email: str) -> U | None:
    """Hand an account the suite registered over HTTP to the fixture's cleanup."""
    row = fetch_one("SELECT u.id, u.user_uid::text AS uid, u.full_name, o.id AS oid, o.org_uid::text AS ouid "
                    "FROM app_users u JOIN organizations o ON o.owner_user_id = u.id AND o.org_type = 'individual' "
                    "WHERE u.email = %s", [email])
    if not row:
        return None
    user = U(int(row["id"]), row["uid"], email, row["full_name"], int(row["oid"]), row["ouid"])
    fx.users.append(user)
    return user


try:
    alice = fx.user("Alice")
    A, anon = api.as_user(alice), api.anonymous()

    s.section("as shipped: nothing is published")
    shipped = service.catalogue()
    s.check("the repository carries the two notices the app links to",
            sorted(p["key"] for p in shipped) == ["privacy", "terms"], [p["key"] for p in shipped])
    s.check("…both unpublished, with no text of their own", all(not p["published"] and p["body"] == "" for p in shipped))
    s.check("the folder's README is not a notice", "readme" not in [p["key"] for p in shipped])
    s.check("nothing is listed", anon.get("/policies").json()["results"] == [])
    s.check("an unpublished notice does not exist", anon.get("/policies/terms").status_code == 404)
    s.check("nothing is pending for anyone", A.get("/policies/pending").json()["results"] == []
            and A.get("/auth/session").json()["pending_policies"] == [])
    s.check("an unpublished notice cannot be accepted",
            A.post("/policies/terms/accept", json={"version": "1"}).status_code == 404)
    email = f"shipped.{fx.run}@{DOMAIN}"
    r = anon.post("/auth/register", json={"email": email, "password": "Long-enough-pass-1", "full_name": "Shipped"})
    s.check("registration asks for no acceptance", r.status_code == 200 and adopt(email) is not None, r.text[:160])

    service.POLICY_DIR = work
    write("terms")
    write("privacy", requires=False, title="Privacy Policy")
    write("draft", published=False)
    write("hollow", body="<!-- nothing approved yet -->")
    (work / "no_version.md").write_text("---\nkey: no_version\npublished: true\n---\nSome text.\n", encoding="utf-8")
    (work / "README.md").write_text("# not a notice\n", encoding="utf-8")

    s.section("published: anyone can read it")
    listed = anon.get("/policies").json()["results"]
    s.check("published notices are listed, without a session", sorted(p["key"] for p in listed) == ["privacy", "terms"],
            listed)
    s.check("…and only those: not a draft, an empty one, or one with no version",
            not {"draft", "hollow", "no_version", "readme"} & {p["key"] for p in listed})
    s.check("the list carries no text", all("body" not in p for p in listed))
    r = anon.get("/policies/terms")
    s.check("the text is served with its version", r.status_code == 200 and r.json()["body"] == TEXT
            and r.json()["version"] == "2026-01-01", r.text[:160])
    s.check("a draft cannot be read by its address", anon.get("/policies/draft").status_code == 404
            and anon.get("/policies/hollow").status_code == 404)

    s.section("published: accepting it")
    anon = api.anonymous()      # a fresh client: nothing above may have left a cookie on it
    s.check("accepting needs a session", anon.post("/policies/terms/accept", json={"version": "2026-01-01"}).status_code == 401
            and anon.get("/policies/pending").status_code == 401)
    pending = A.get("/policies/pending").json()["results"]
    s.check("the one that needs acceptance is pending; the one that does not is not",
            [p["key"] for p in pending] == ["terms"], pending)
    s.check("the session says so too, for the banner",
            [p["key"] for p in A.get("/auth/session").json()["pending_policies"]] == ["terms"])
    r = A.post("/policies/terms/accept", json={"version": "2025-01-01"})
    s.check("a version that is not the one in force is refused, naming the current one", r.status_code == 409
            and r.json()["detail"]["code"] == "stale_version"
            and r.json()["detail"]["current_version"] == "2026-01-01", r.text[:200])
    r = A.post("/policies/terms/accept", json={"version": "2026-01-01", "on_behalf_of": 1})
    s.check("the body is strict", r.status_code == 422 and "on_behalf_of" in r.text)
    r = A.post("/policies/terms/accept", json={"version": "2026-01-01"})
    request_id = r.headers.get("x-request-id")
    s.check("the version in force is accepted", r.status_code == 200 and r.json()["accepted"] is True, r.text[:160])
    A.post("/policies/terms/accept", json={"version": "2026-01-01"})
    rows = fetch_all("SELECT policy_key, version, request_ref FROM policy_acceptances WHERE user_id = %s", [alice.id])
    s.check("accepting twice is one row, tied to the request that made it", len(rows) == 1
            and rows[0]["request_ref"] == request_id, rows)
    s.check("…and one audit event", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND event_type = 'POLICY_ACCEPTED'",
        [alice.id])["n"] == 1)
    s.check("the row holds a key and a version, not the text", sorted(fetch_one(
        "SELECT * FROM policy_acceptances WHERE user_id = %s", [alice.id]).keys())
            == ["accepted_at", "id", "policy_key", "request_ref", "user_id", "version"])
    s.check("nothing is pending any more", A.get("/policies/pending").json()["results"] == []
            and A.get("/auth/session").json()["pending_policies"] == [])

    s.section("a new version asks again")
    write("terms", version="2026-06-01", body=TEXT + "\n\n## 2. Changes\n\nA new clause.")
    pending = A.get("/policies/pending").json()["results"]
    s.check("the new version is pending", [(p["key"], p["version"]) for p in pending] == [("terms", "2026-06-01")],
            pending)
    s.check("the old acceptance is kept as a record", fetch_one(
        "SELECT count(*) AS n FROM policy_acceptances WHERE user_id = %s AND version = '2026-01-01'", [alice.id])["n"] == 1)
    s.check("the old version can no longer be accepted",
            A.post("/policies/terms/accept", json={"version": "2026-01-01"}).status_code == 409)
    A.post("/policies/terms/accept", json={"version": "2026-06-01"})
    s.check("accepting the new one clears it", A.get("/policies/pending").json()["results"] == [] and fetch_one(
        "SELECT count(*) AS n FROM policy_acceptances WHERE user_id = %s", [alice.id])["n"] == 2)

    s.section("registration needs the required acceptances")
    email = f"newcomer.{fx.run}@{DOMAIN}"
    form = {"email": email, "password": "Long-enough-pass-1", "full_name": "Newcomer"}
    r = anon.post("/auth/register", json=form)
    s.check("without them it is refused, naming what is missing", r.status_code == 422
            and r.json()["detail"]["code"] == "policy_acceptance_required"
            and [p["key"] for p in r.json()["detail"]["policies"]] == ["terms"], r.text[:240])
    s.check("…and no account is created", fetch_one("SELECT count(*) AS n FROM app_users WHERE email = %s", [email])["n"] == 0)
    r = anon.post("/auth/register", json={**form, "accepted_policies": [{"key": "terms", "version": "2026-01-01"}]})
    s.check("an out-of-date acceptance does not count", r.status_code == 422 and fetch_one(
        "SELECT count(*) AS n FROM app_users WHERE email = %s", [email])["n"] == 0)
    r = anon.post("/auth/register", json={**form, "accepted_policies": [{"key": "terms", "version": "2026-06-01"}]})
    newcomer = adopt(email)
    s.check("with the version in force, the account is created", r.status_code == 200 and newcomer is not None, r.text[:160])
    s.check("…with its acceptance on record from the first moment", newcomer is not None and fetch_one(
        "SELECT count(*) AS n FROM policy_acceptances WHERE user_id = %s AND policy_key = 'terms' "
        "AND version = '2026-06-01' AND request_ref = %s", [newcomer.id, r.headers.get("x-request-id")])["n"] == 1)
    s.check("…and nothing pending", newcomer is not None and service.pending(newcomer.id) == [])
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    service.POLICY_DIR = SHIPPED
    shutil.rmtree(work, ignore_errors=True)

s.finish(fx)
