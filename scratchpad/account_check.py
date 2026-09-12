"""End-to-end check of the account, security and notification endpoints.

Runs against a live backend in either state. With AUTH_DISABLED=true it acts as
the dev user, which is how it has always run; with authentication enforced it
signs in first (set CHECK_PASSWORD). The sign-in flow itself is covered
separately by auth_check.py, which requires AUTH_DISABLED=false.

    python Backend/scratchpad/account_check.py [base_url]

Self-cleaning: the profile it edits is restored, the avatar it uploads is
deleted, 2FA is turned back off and the notifications it creates are removed.
"""
from __future__ import annotations

import io
import sys

import httpx
import pyotp

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8001"
PASSWORD = "MadhavCheck123"

passed = failed = 0


def check(name, ok, detail=""):
    global passed, failed
    print(("  PASS  " if ok else "  FAIL  ") + name + ((" -- " + str(detail)) if detail else ""))
    if ok:
        passed += 1
    else:
        failed += 1


def tiny_png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (8, 8), (0, 23, 75)).save(buf, format="PNG")
    return buf.getvalue()


c = httpx.Client(base_url=BASE, timeout=30.0)

# No-op while the backend has auth disabled, which is how this suite has
# always run. httpx keeps the cookie itself once signed in.
sys.path.insert(0, ".")
from Backend.auth.check_session import ensure_session  # noqa: E402

ensure_session(c)

print("\n[1] Profile")
before = c.get("/account/profile").json()
check("GET /account/profile returns the dev user", bool(before.get("user_uid")), before.get("email"))
check("it never leaks a server filesystem path", "avatar_path" not in before)

r = c.patch("/account/profile", json={"designation": "Senior Advocate", "bar_id": "TEST/9999/2026"})
after = r.json()
check("PATCH updates the fields it was given", after.get("designation") == "Senior Advocate")
check("and the bar id alongside it", after.get("bar_id") == "TEST/9999/2026")
check(
    "PATCH is partial -- an omitted field is untouched",
    c.patch("/account/profile", json={"bio": "Check bio"}).json().get("designation") == "Senior Advocate",
)
check("full_name still writes through to app_users", c.patch("/account/profile", json={"full_name": before.get("full_name")}).status_code == 200)

print("\n[2] Preferences")
c.put("/account/preferences", json={"preferences": {"theme": "dark", "density": "compact"}})
prefs = c.get("/account/preferences").json()["preferences"]
check("PUT then GET round-trips the document", prefs.get("theme") == "dark", prefs)
c.put("/account/preferences", json={"preferences": {"theme": "system"}})
check(
    "PUT replaces rather than merges (the frontend owns defaults)",
    "density" not in c.get("/account/preferences").json()["preferences"],
)

print("\n[3] Avatar")
r = c.post("/account/avatar", files={"file": ("a.png", tiny_png(), "image/png")})
url = r.json().get("avatar_url")
check("POST stores the image and returns a URL", bool(url), url)
if url:
    img = c.get(url)
    check("the URL serves the bytes back", img.status_code == 200 and img.content[:4] == b"\x89PNG")
r = c.post("/account/avatar", files={"file": ("a.txt", b"not an image", "text/plain")})
check("a non-image is rejected", r.status_code == 400, r.text[:80])
check("DELETE clears it", c.request("DELETE", "/account/avatar").json().get("avatar_url") is None)
check("and the URL 404s afterwards", c.get(url).status_code == 404 if url else False)

print("\n[4] Password")
c.post("/account/password", json={"new_password": PASSWORD})
check("a first password can be set with no current one", c.get("/account/security").json()["has_password"])
check(
    "a weak password is refused",
    c.post("/account/password", json={"current_password": PASSWORD, "new_password": "short"}).status_code == 400,
)
check(
    "the wrong current password is refused",
    c.post("/account/password", json={"current_password": "nope", "new_password": "AnotherOne99"}).status_code == 400,
)
check(
    "the right current password is accepted",
    c.post("/account/password", json={"current_password": PASSWORD, "new_password": PASSWORD}).status_code == 200,
)

print("\n[5] Two-factor")
enrol = c.post("/account/2fa/enrol").json()
secret = enrol.get("secret")
check("enrolment returns a secret", bool(secret))
check("and a rendered QR, so the frontend needs no QR library", str(enrol.get("qr_data_uri", "")).startswith("data:image/png;base64,"))
check("enrolling alone does not switch 2FA on", c.get("/account/security").json()["two_factor_enabled"] is False)
check("a wrong code is refused", c.post("/account/2fa/verify", json={"code": "000000"}).status_code == 400)

codes = c.post("/account/2fa/verify", json={"code": pyotp.TOTP(secret).now()}).json().get("backup_codes", [])
check("a real TOTP code enables it", len(codes) == 8, str(len(codes)) + " codes")
summary = c.get("/account/security").json()
check("the security summary reflects it", summary["two_factor_enabled"] and summary["backup_codes_remaining"] == 8)
check("the summary carries no secret", "totp_secret" not in summary and "backup_codes" not in summary)
fresh = c.post("/account/2fa/backup-codes").json().get("backup_codes", [])
check("backup codes can be regenerated", len(fresh) == 8 and fresh != codes)
check(
    "disabling needs the password",
    c.post("/account/2fa/disable", json={"password": "wrong"}).status_code == 400,
)
check("and works with it", c.post("/account/2fa/disable", json={"password": PASSWORD}).json()["enabled"] is False)

print("\n[6] Notifications")
start = c.get("/notifications?count_only=true").json()["count"]
sys.path.insert(0, ".")
from Backend.notifications.service import notify  # noqa: E402

notify("hearing", "Check hearing", body="from account_check", href="/workspace/calendar",
       entity_type="check", entity_uid="check-1")
notify("hearing", "Check hearing again", entity_type="check", entity_uid="check-1")
after_count = c.get("/notifications?count_only=true").json()["count"]
check("notify() writes a row", after_count == start + 1, "was " + str(start) + ", now " + str(after_count))
check("and dedupes on the same entity", after_count == start + 1)
notify("not-a-real-type", "should be dropped", entity_type="check", entity_uid="check-2")
check("an unknown type is dropped, not stored", c.get("/notifications?count_only=true").json()["count"] == after_count)

rows = c.get("/notifications?status=unread&limit=5").json()["results"]
check("the feed returns the row", any(r["title"] == "Check hearing" for r in rows))
row = next(r for r in rows if r["title"] == "Check hearing")
check("it carries a real timestamp, not a rendered string", bool(row.get("created_at")) and "ago" not in str(row.get("created_at")))
check("and no label, icon or colour -- those stay frontend-side",
      not any(k in row for k in ("label", "icon", "color", "group", "time")))

unread_before = c.get("/notifications?status=unread&count_only=true").json()["count"]
c.post("/notifications/read", json={"notification_uids": [row["notification_uid"]]})
unread_after = c.get("/notifications?status=unread&count_only=true").json()["count"]
check("mark-read decrements the unread count", unread_after == unread_before - 1)
c.post("/notifications/read-all")
check("mark-all-read clears it", c.get("/notifications?status=unread&count_only=true").json()["count"] == 0)
# `count_only` must agree with the list it replaces -- compared against a page
# big enough to hold everything, not a fixed 200. With a hard 200 this assertion
# started failing the moment the table passed that many rows, which says nothing
# about the endpoint: the list was correctly capped and the count was correctly
# larger. `limit` maxes out at 200 per request, so page through.
total = c.get("/notifications?count_only=true").json()["count"]
listed = 0
while True:
    page = c.get(f"/notifications?limit=200&offset={listed}").json()["results"]
    listed += len(page)
    if len(page) < 200:
        break
check("count_only agrees with the list it replaces", total == listed, f"{total} vs {listed}")

print("\n[7] Export and sessions")
export = c.get("/account/export").json()
check("export includes the profile", bool(export.get("profile", {}).get("user_uid")))
for key in ("preferences", "matters", "practice_items", "events", "documents", "sessions"):
    check("export includes " + key, key in export)
check("export carries real matters, not a stub", isinstance(export["matters"], list) and len(export["matters"]) > 0)
check("session list is empty with auth disabled", c.get("/account/sessions").json()["results"] == [])

print("\n[8] Cleanup")
from Backend.db import execute  # noqa: E402

execute("DELETE FROM notifications WHERE entity_type = 'check'")
execute("UPDATE user_credentials SET password_hash = NULL, password_updated_at = NULL")
c.patch("/account/profile", json={
    "designation": before.get("designation"),
    "bar_id": before.get("bar_id"),
    "bio": before.get("bio"),
})
c.put("/account/preferences", json={"preferences": {}})
check("restored", c.get("/account/security").json()["has_password"] is False)

print("\n" + ("ALL PASS" if failed == 0 else str(failed) + " FAILED") + " (" + str(passed) + " passed)")
sys.exit(0 if failed == 0 else 1)
