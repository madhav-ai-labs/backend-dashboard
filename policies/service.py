"""Notices as versioned files, and acceptance as a row.

    catalogue()                         -> every policy file, published or not
    published()                         -> the ones a person can read and accept
    get(key)                            -> one published policy, with its text
    pending(user_id)                    -> published versions this person has not accepted
    accept(user_id, key, version)       -> record it (idempotent)
    check_registration(accepted)        -> PolicyError unless every required one is accepted

**Why a file and a row.** A notice shown in the browser proves nothing about
what anyone agreed to. Two facts have to be kept: exactly which words were in
force (the file, under version control, with a version in its header) and that
this person accepted that version, when (`policy_acceptances`). The row stores
no copy of the text and nothing the user wrote.

**A new version asks again.** Acceptance is per version. Publishing a new
version of a file makes it pending for everyone, which is what the banner in
the app reads.

**Nothing unpublished is ever shown.** A file with `published: false`, no
version or no body does not exist as far as any route is concerned. That is the
state every file ships in: the engineering is here, the words are counsel's.

File format — a header between `---` lines, then Markdown:

    ---
    key: privacy
    title: Privacy Policy
    version: "2026-11-01"
    published: true
    requires_acceptance: true
    effective_from: 2026-11-01
    ---
    (the text)
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from Backend.db import db_cursor, fetch_all
from Backend.services.audit import audit_event

#: Where the policy files live. A module attribute so a check suite can point
#: it at a directory of its own.
POLICY_DIR = Path(__file__).resolve().parents[1] / "compliance" / "policies"

_KEY = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
_VERSION = re.compile(r"^[A-Za-z0-9._-]{1,40}$")
_HEADER = re.compile(r"\A---\s*\n(?P<head>.*?)\n---\s*\n?(?P<body>.*)\Z", re.DOTALL)
_TRUE = ("true", "yes", "1")

_cache: dict[str, Any] = {"signature": None, "policies": []}


class PolicyError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, data: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data or {}


def _parse(path: Path) -> dict[str, Any] | None:
    match = _HEADER.match(path.read_text(encoding="utf-8"))
    if not match:
        return None
    head: dict[str, str] = {}
    for line in match.group("head").splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            name, _, value = line.partition(":")
            head[name.strip().lower()] = value.strip().strip("\"'")
    key = head.get("key") or path.stem
    if not _KEY.match(key):
        return None
    # A comment is a note to whoever edits the file, not part of the notice.
    body = re.sub(r"<!--.*?-->", "", match.group("body"), flags=re.DOTALL).strip()
    version = head.get("version") or ""
    return {
        "key": key,
        "title": head.get("title") or key.replace("_", " ").title(),
        "version": version,
        "effective_from": head.get("effective_from") or None,
        "requires_acceptance": (head.get("requires_acceptance") or "true").lower() in _TRUE,
        "body": body,
        # Published only when someone said so AND there is something to publish.
        "published": (head.get("published") or "").lower() in _TRUE and bool(_VERSION.match(version)) and bool(body),
    }


def catalogue() -> list[dict[str, Any]]:
    """Every policy file, parsed. Re-read when a file changes."""
    folder = Path(POLICY_DIR)
    files = sorted(folder.glob("*.md")) if folder.is_dir() else []
    signature = (str(folder), tuple((f.name, f.stat().st_mtime_ns, f.stat().st_size) for f in files))
    if _cache["signature"] != signature:
        _cache["policies"] = [p for p in (_parse(f) for f in files if f.name.lower() != "readme.md") if p]
        _cache["signature"] = signature
    return list(_cache["policies"])


def published() -> list[dict[str, Any]]:
    return [p for p in catalogue() if p["published"]]


def _public(policy: dict[str, Any], *, with_body: bool = False) -> dict[str, Any]:
    out = {k: policy[k] for k in ("key", "title", "version", "effective_from", "requires_acceptance")}
    if with_body:
        out["body"] = policy["body"]
    return out


def listing() -> list[dict[str, Any]]:
    return [_public(p) for p in published()]


def get(key: str) -> dict[str, Any]:
    for policy in published():
        if policy["key"] == key:
            return _public(policy, with_body=True)
    raise PolicyError("not_found", "Not found.", status=404)


def pending(user_id: int) -> list[dict[str, Any]]:
    """Published versions that need this person's acceptance and do not have it.

    Each carries `previously_accepted`: whether this person ever accepted *any*
    version of that document. It is the difference between "this has been
    updated" and "please read this", and the screen cannot work it out for
    itself — a first publication and a revision look identical from the
    pending list alone.

    It matters on exactly one day and to everybody at once. The first time a
    notice is published, every account is prompted, and telling them all that
    something "has been updated" when they have never seen it is both wrong
    and the kind of wrong that erodes trust in a legal product.
    """
    required = [p for p in published() if p["requires_acceptance"]]
    if not required:
        return []       # the common case, and it costs no query
    rows = fetch_all("SELECT policy_key, version FROM policy_acceptances WHERE user_id = %s", [user_id])
    accepted = {(r["policy_key"], r["version"]) for r in rows}
    ever = {r["policy_key"] for r in rows}
    out = []
    for policy in required:
        if (policy["key"], policy["version"]) in accepted:
            continue
        out.append({**_public(policy), "previously_accepted": policy["key"] in ever})
    return out


def accept(user_id: int, key: str, version: str, *, organization_id: int | None = None,
           request_ref: str | None = None, cur=None) -> dict[str, Any]:
    """Record that this person accepted this version. Accepting twice is one row."""
    current = next((p for p in published() if p["key"] == key), None)
    if current is None:
        raise PolicyError("not_found", "Not found.", status=404)
    if version != current["version"]:
        # Accepting a version that is no longer the one in force would record
        # agreement to words the person may not have been shown.
        raise PolicyError("stale_version", "That document has been updated. Please read the current version.",
                          status=409, data={"current_version": current["version"]})

    def write(c) -> bool:
        c.execute(
            "INSERT INTO policy_acceptances (user_id, policy_key, version, request_ref) VALUES (%s, %s, %s, %s) "
            "ON CONFLICT (user_id, policy_key, version) DO NOTHING RETURNING id",
            [user_id, key, version, request_ref])
        return c.fetchone() is not None

    if cur is not None:
        created = write(cur)
    else:
        with db_cursor(commit=True) as own:
            created = write(own)
    if created:
        audit_event("policy.accepted", "policy", key, organization_id=organization_id, user_id=user_id,
                    metadata={"policy": key, "version": version})
    return {"accepted": True, "key": key, "version": version}


def check_registration(accepted: list[dict[str, str]] | None) -> list[dict[str, Any]]:
    """The policies a new account must accept, given what the form sent.

    Returns them (for the caller to record once the account exists) or raises,
    naming what is missing. With nothing published this returns [] and asks
    for nothing.
    """
    required = [p for p in published() if p["requires_acceptance"]]
    sent = {(str(a.get("key")), str(a.get("version"))) for a in (accepted or [])}
    missing = [_public(p) for p in required if (p["key"], p["version"]) not in sent]
    if missing:
        raise PolicyError("policy_acceptance_required",
                          "Please read and accept: " + ", ".join(p["title"] for p in missing) + ".",
                          status=422, data={"policies": missing})
    return [_public(p) for p in required]
