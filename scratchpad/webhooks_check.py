"""Outbound signed webhooks: the guard, the signature, the secret, the relay.

    Backend\\.venv\\Scripts\\python.exe Backend\\scratchpad\\webhooks_check.py

Run from the workspace root, one suite at a time, with nothing else touching
the database.

The parts that need no database run always. The parts that do are skipped with
a reason when `schema/webhooks.sql` has not been applied, rather than failing —
an unapplied schema is the ordinary state of a deployment that has not turned
webhooks on, and a suite that cannot tell that from a bug is not much use.

## What this is actually guarding against

Three things, in order of how much damage they do:

1. **Server-side request forgery.** A tenant admin types a URL and the server
   requests it from inside the network. Most of these assertions are about
   addresses that look fine and are not.
2. **A signature that proves nothing.** Signing with a fallback secret, or
   leaving the timestamp outside the signed message so a captured delivery can
   be replayed for ever.
3. **A secret at rest.** There is meant to be none. The suite checks the table
   as well as the code, because "we derive it" is only true until somebody adds
   a convenient column.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from Backend.db import db_cursor, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.webhooks import guard, payload as payload_mod, secrets, signing  # noqa: E402

PASS = 0
FAIL = 0
SKIP = 0
FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}{f' -- {detail}' if detail else ''}")
    if ok:
        PASS += 1
    else:
        FAIL += 1
        FAILURES.append(name)


def skip(name: str, why: str) -> None:
    global SKIP
    SKIP += 1
    print(f"  SKIP  {name} -- {why}")


def section(title: str) -> None:
    print(f"\n{title}")


def refuses(url: str) -> tuple[bool, str]:
    """Whether the guard refuses a URL, and the code it refused with."""
    try:
        guard.resolve(url)
    except guard.Refused as exc:
        return True, exc.code
    except Exception as exc:  # noqa: BLE001 - a DNS failure is still a refusal to send
        return True, type(exc).__name__
    return False, ""


print("== webhooks ==")

# ---------------------------------------------------------------------------
section("[1] The guard refuses what must never be requested")
# ---------------------------------------------------------------------------

for url, why in [
    ("http://example.com/hook", "plain http"),
    ("ftp://example.com/hook", "not even http"),
    ("https://user:pass@93.184.216.34/hook", "credentials in the URL"),
    ("https://93.184.216.34:9000/hook", "a non-default port"),
    ("https://93.184.216.34/hook#frag", "a fragment"),
    ("", "nothing at all"),
]:
    ok, code = refuses(url)
    check(f"refuses {why}", ok, code or "ACCEPTED")

# Literals, so none of this depends on DNS resolving the way a test expects.
for address, why in [
    ("127.0.0.1", "loopback"),
    ("10.0.0.5", "a private range"),
    ("192.168.1.10", "a home network"),
    ("172.16.4.4", "the other private range"),
    # ⚠️ The one that matters most: the cloud instance metadata service. A
    # webhook pointed here reads the host's own credentials.
    ("169.254.169.254", "the cloud metadata address"),
    ("0.0.0.0", "the unspecified address"),
    ("[::1]", "IPv6 loopback"),
    ("[fc00::1]", "IPv6 unique-local"),
    # ::ffff:127.0.0.1 is loopback wearing a hat; `is_private` alone does not
    # catch every form of it, which is why `_public` unwraps the mapping.
    ("[::ffff:127.0.0.1]", "IPv4-mapped loopback"),
]:
    ok, code = refuses(f"https://{address}/hook")
    check(f"refuses {why} ({address})", ok and code == "url_not_public", code or "ACCEPTED")

# A public literal must pass, or the guard is just "refuse everything".
try:
    target = guard.resolve("https://93.184.216.34/hook")
    check("accepts a public address", target.addresses == ("93.184.216.34",), str(target.addresses))
    url, host = guard.pinned(target)
    check("pins the connection to the address it checked",
          url.startswith("https://93.184.216.34:443/") and host == "93.184.216.34", url)
except guard.Refused as exc:
    check("accepts a public address", False, exc.code)

# Pinning a name: the request goes to the IP, the Host header keeps the name.
class _FakeTarget(guard.Target):
    pass


pinned_url, pinned_host = guard.pinned(
    guard.Target("https://hooks.example.com/x", "hooks.example.com", 443, "/x", ("93.184.216.34",)))
check("a pinned request keeps the real hostname for TLS and Host",
      pinned_url == "https://93.184.216.34:443/x" and pinned_host == "hooks.example.com",
      f"{pinned_url} host={pinned_host}")

# DNS-dependent, so tolerant: a name that resolves to loopback must be refused,
# but a machine with no DNS must not fail the suite for it.
ok, code = refuses("https://localhost/hook")
if code in ("url_dns_failed", "gaierror"):
    skip("refuses a name that resolves to loopback", "no DNS on this machine")
else:
    check("refuses a name that resolves to loopback", ok and code == "url_not_public", code)

# ---------------------------------------------------------------------------
section("[2] The signature proves what it claims to")
# ---------------------------------------------------------------------------

SECRET = "whsec_" + "a" * 64
BODY = json.dumps({"type": "hearing.date_changed", "data": {"hearing_date": "2027-01-19"}}).encode()

header, ts = signing.sign(SECRET, BODY)
try:
    signing.verify(SECRET, BODY, header)
    check("a signature it just made verifies", True)
except signing.SignatureError as exc:
    check("a signature it just made verifies", False, str(exc))


def rejects(secret, body, hdr, **kw) -> bool:
    try:
        signing.verify(secret, body, hdr, **kw)
    except signing.SignatureError:
        return True
    return False


check("a different secret does not verify", rejects(SECRET[:-1] + "b", BODY, header))
check("a tampered body does not verify", rejects(SECRET, BODY + b" ", header))
check("no secret is a refusal, never a pass", rejects(None, BODY, header))
check("no signature is a refusal", rejects(SECRET, BODY, None))
check("a malformed header is a refusal", rejects(SECRET, BODY, "garbage"))
check("a header with no v1 is a refusal", rejects(SECRET, BODY, f"t={ts}"))

# ⚠️ The timestamp is INSIDE the signed message. Editing it to make an old
# delivery look fresh must break the signature, not extend its life.
_, sig = signing.parse(header)
forged = f"t={ts + 10_000},v1={sig}"
check("the timestamp cannot be edited to refresh a captured delivery",
      rejects(SECRET, BODY, forged))

old_header, _ = signing.sign(SECRET, BODY, timestamp=int(time.time()) - 4000)
check("a delivery older than the tolerance is refused", rejects(SECRET, BODY, old_header))
check("…and the same one verifies inside its window",
      not rejects(SECRET, BODY, old_header, tolerance=0))

# ---------------------------------------------------------------------------
section("[3] The secret is derived, and there is none at rest")
# ---------------------------------------------------------------------------

os.environ["WEBHOOK_SIGNING_KEY"] = "k" * 48
from Backend.config import get_settings  # noqa: E402

get_settings.cache_clear()

uid_a, uid_b = str(uuid.uuid4()), str(uuid.uuid4())
s1 = secrets.derive(uid_a, 1)
check("a derived secret is stable", s1 == secrets.derive(uid_a, 1))
check("…differs per endpoint", s1 != secrets.derive(uid_b, 1))
check("…and rotation produces a different one", s1 != secrets.derive(uid_a, 2))
check("it is prefixed and long enough to be a secret",
      s1.startswith("whsec_") and len(s1) == len("whsec_") + 64, f"len={len(s1)}")

os.environ["WEBHOOK_SIGNING_KEY"] = "too-short"
get_settings.cache_clear()
check("a deployment with no usable key reports itself unconfigured", not secrets.configured())
try:
    secrets.derive(uid_a, 1)
    check("…and refuses to sign rather than using a fallback", False, "it signed")
except secrets.NoSigningKey:
    check("…and refuses to sign rather than using a fallback", True)

os.environ["WEBHOOK_SIGNING_KEY"] = "k" * 48
get_settings.cache_clear()

# ---------------------------------------------------------------------------
section("[4] The payload carries the slots and nothing else")
# ---------------------------------------------------------------------------

body = payload_mod.build(
    event_type="hearing.date_changed", event_uid="e-1", delivery_uid="d-1",
    matter_uid="m-1", matter_reference="CRL/2026/4417",
    slots={"case_ref": "CRL/2026/4417", "hearing_date": "2027-01-19",
           # None of these are declared slots. Every one must be dropped.
           "lawyer_note": "client is unreliable, get fees up front",
           "strategy": "settle", "document_text": "..."},
    occurred_at=None, created_at=None)
flat = json.dumps(body)
check("a declared slot survives", body["data"].get("hearing_date") == "2027-01-19")
check("an undeclared slot is dropped", "lawyer_note" not in flat, flat[:120])
check("…and so is anything else not in the catalog",
      "strategy" not in flat and "document_text" not in flat)
check("the matter reference travels, so a receiver can route it",
      body["matter"]["reference"] == "CRL/2026/4417")
check("the body names its own id, for deduplication", body["id"] == "d-1")
check("it declares a version, so a parser can branch", body["api_version"] == payload_mod.VERSION)

ping = payload_mod.ping("d-2")
check("a test delivery says plainly that no client was told",
      "No client was told" in json.dumps(ping))

# ---------------------------------------------------------------------------
section("[5] Against the database")
# ---------------------------------------------------------------------------

init_pool()
from Backend.webhooks import delivery  # noqa: E402

if not delivery.installed():
    skip("the schema is applied", "schema/webhooks.sql has not been applied")
    skip("no column holds a secret", "schema/webhooks.sql has not been applied")
    skip("one event queues one delivery per endpoint", "schema/webhooks.sql has not been applied")
    skip("an unsubscribed event type queues nothing", "schema/webhooks.sql has not been applied")
    skip("a refused URL is terminal and does not blame the endpoint",
         "schema/webhooks.sql has not been applied")
else:
    check("the schema is applied", True)

    # ⚠️ "The secret is derived, not stored" is only true until somebody adds a
    # convenient column. Assert it against the live table, not the source.
    cols = [r["column_name"] for r in fetch_all(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name IN ('webhook_endpoints','webhook_deliveries','webhook_attempts')")]
    leaky = [c for c in cols if "secret" in c and c not in ("secret_version", "secret_rotated_at")]
    check("no column holds a secret", not leaky, ",".join(leaky))

    org = fetch_one("SELECT id FROM organizations ORDER BY id LIMIT 1")
    other = fetch_one("SELECT id FROM organizations WHERE id <> %s ORDER BY id LIMIT 1",
                      [org["id"]]) if org else None
    if not org:
        skip("one event queues one delivery per endpoint", "no organization on this database")
    else:
        org_id = int(org["id"])
        made: list[int] = []
        try:
            with db_cursor(commit=True) as cur:
                cur.execute(
                    "INSERT INTO webhook_endpoints (organization_id, url, description, event_types) "
                    "VALUES (%s, %s, 'suite', %s) RETURNING id, endpoint_uid::text AS uid",
                    [org_id, f"https://93.184.216.34/suite-{uuid.uuid4()}",
                     ["hearing.date_changed"]])
                ep = dict(cur.fetchone())
                made.append(ep["id"])

            ev = {"id": None, "event_uid": str(uuid.uuid4())}
            with db_cursor(commit=True) as cur:
                first = delivery.enqueue(
                    cur, org_id=org_id, event_type="hearing.date_changed", event_id=None,
                    event_uid=ev["event_uid"], matter_uid="m", matter_reference="CRL/1",
                    slots={"case_ref": "CRL/1", "hearing_date": "2027-01-19"},
                    occurred_at=None, created_at=None)
                # The same event again: the relay running twice must send once.
                second = delivery.enqueue(
                    cur, org_id=org_id, event_type="hearing.date_changed", event_id=None,
                    event_uid=ev["event_uid"], matter_uid="m", matter_reference="CRL/1",
                    slots={"case_ref": "CRL/1", "hearing_date": "2027-01-19"},
                    occurred_at=None, created_at=None)
            check("one event queues one delivery per endpoint", first == 1 and second == 0,
                  f"{first} then {second}")

            with db_cursor(commit=True) as cur:
                none_queued = delivery.enqueue(
                    cur, org_id=org_id, event_type="hearing.cancelled", event_id=None,
                    event_uid=str(uuid.uuid4()), matter_uid="m", matter_reference="CRL/1",
                    slots={}, occurred_at=None, created_at=None)
            check("an unsubscribed event type queues nothing", none_queued == 0, str(none_queued))

            if other:
                with db_cursor(commit=True) as cur:
                    cross = delivery.enqueue(
                        cur, org_id=int(other["id"]), event_type="hearing.date_changed",
                        event_id=None, event_uid=str(uuid.uuid4()), matter_uid="m",
                        matter_reference="CRL/1", slots={}, occurred_at=None, created_at=None)
                check("another workspace's event does not reach this endpoint", cross == 0,
                      str(cross))
            else:
                skip("another workspace's event does not reach this endpoint",
                     "only one organization on this database")

            # Point it somewhere the guard must refuse, then run the relay. The
            # delivery must settle 'refused' (terminal, no retry) and the
            # endpoint's health must NOT be marked down: the configuration is
            # wrong, the receiver did nothing.
            with db_cursor(commit=True) as cur:
                cur.execute("UPDATE webhook_endpoints SET url = %s WHERE id = %s",
                            ["https://169.254.169.254/hook", ep["id"]])
                cur.execute("UPDATE webhook_deliveries SET available_at = NOW() "
                            "WHERE endpoint_id = %s", [ep["id"]])
            delivery.deliver_due(10)
            row = fetch_one(
                "SELECT state, last_error_code FROM webhook_deliveries WHERE endpoint_id = %s "
                "ORDER BY id DESC LIMIT 1", [ep["id"]])
            health = fetch_one(
                "SELECT consecutive_failures, status FROM webhook_endpoints WHERE id = %s",
                [ep["id"]])
            check("a refused URL is terminal and does not blame the endpoint",
                  (row or {}).get("state") == "refused"
                  and int((health or {}).get("consecutive_failures", 0)) == 0,
                  f"{(row or {}).get('state')} / failures={(health or {}).get('consecutive_failures')}")
            check("…and the reason recorded is the guard's own code",
                  (row or {}).get("last_error_code") == "url_not_public",
                  str((row or {}).get("last_error_code")))

            # Nothing anywhere in the delivery or attempt rows may contain a secret.
            dumped = json.dumps(fetch_all(
                "SELECT payload::text AS p, last_error_code FROM webhook_deliveries "
                "WHERE endpoint_id = %s", [ep["id"]]), default=str)
            check("no secret appears in a delivery row", "whsec_" not in dumped)
        finally:
            with db_cursor(commit=True) as cur:
                for endpoint_id in made:
                    cur.execute("DELETE FROM webhook_endpoints WHERE id = %s", [endpoint_id])

print()
if FAIL:
    print(f"{FAIL} FAILED ({PASS} passed, {SKIP} skipped): {', '.join(FAILURES)}")
    sys.exit(1)
print(f"ALL PASS ({PASS} passed{f', {SKIP} skipped' if SKIP else ''})")
