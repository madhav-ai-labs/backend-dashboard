"""No leakage through search, AI, counts, notifications, audit or errors.

    python Backend/scratchpad/authz_leakage_check.py

* a static scan: no retrieval, search, research, study, drafting-evidence, LLM
  or healing module reads tenant workspace tables or imports the package that
  does — a matter's content reaches a model only as a context pack assembled
  by `casespace/`, through a scope that authorized it — and private document
  tables are read only by the modules that authorize first;
* search suggestions never surface unreviewed aliases;
* notification feeds, counts and previews follow current access;
* denied probes are recorded in the prober's own audit chain, without the
  victim's resource id;
* job lists, invitation previews and error bodies say nothing about other
  tenants.

Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

import re
import secrets
from pathlib import Path

from authz_fixture import Fixture, Suite
from authz_http import Api, body

from Backend.db import db_cursor, execute, fetch_all, fetch_one

s = Suite("authorization leakage")
fx = Fixture()
api = Api()
BACKEND = Path(__file__).resolve().parents[1]
alias_ids: list[int] = []

try:
    # ------------------------------------------------------------ static scan
    s.section("static: private tables stay behind the authorization layer")
    CORPUS_PACKAGES = ("rag", "retrieval", "search", "research", "drafting", "precedent", "traditional",
                       "boolean", "llm", "embeddings", "healing", "cases", "study")
    TENANT_TABLES = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|matters|events|"
                               r"practice_items)\b")
    # The one named exception. Drafting inside a matter is the same drafting
    # given that matter's context (CaseSpace specification §18), so the
    # drafting router may import exactly one module, `casespace.draft_context`.
    # That module opens the scope as the person the draft is for and hands back
    # a fenced block; the router never sees the scope, the pack or the facts.
    # Nothing else in these packages may import anything from `casespace`.
    ALLOWED_IMPORTS = {"drafting/drafting_router.py": {"from Backend.casespace import draft_context"}}
    offenders = []
    importers = []
    used_exception: set[str] = set()
    for package in CORPUS_PACKAGES:
        for path in (BACKEND / package).rglob("*.py"):
            text = path.read_text(encoding="utf-8", errors="replace")
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            rel = path.relative_to(BACKEND).as_posix()
            # docstrings may name a table; SQL does so inside FROM/JOIN/INTO/UPDATE
            for m in re.finditer(r"(FROM|JOIN|INTO|UPDATE)\s+" + TENANT_TABLES.pattern, code, re.IGNORECASE):
                offenders.append(f"{path.relative_to(BACKEND)}: {m.group(0)}")
            # The table rule would mean little if one of these could simply
            # import the package that is allowed to read them.
            for m in re.finditer(r"^\s*((?:from|import)\s+Backend\.casespace\b[^\n]*)", code, re.MULTILINE):
                line = " ".join(m.group(1).split())
                if line in ALLOWED_IMPORTS.get(rel, ()):
                    used_exception.add(rel)
                else:
                    importers.append(f"{rel}: {line}")
    s.check("no corpus/search/AI/research/drafting/healing module reads a tenant workspace table",
            not offenders, offenders[:5])
    s.check("and none of them imports the package that reads a matter's content",
            not importers, importers[:5])
    s.check("the one exception is the drafting router importing the drafting context, and nothing more",
            used_exception == {"drafting/drafting_router.py"}, sorted(used_exception))
    draft_door = (BACKEND / "casespace" / "draft_context.py").read_text(encoding="utf-8")
    s.check("and that module reads a matter's documents only through a scope, and its text only through a pack",
            not re.search(r"(FROM|JOIN)\s+workspace_document", draft_door, re.IGNORECASE)
            and "cs_context.assemble(" in draft_door and ".render(" in draft_door
            and "cs_scope.for_job(" in draft_door)
    DOC_READERS = {"documents/service.py", "workspaces/service.py", "account/service.py", "authz/resources.py",
                   # The matter scope: the one door through which a matter's
                   # documents reach a prompt, an index or a case-scoped search.
                   # It authorizes on opening and filters every read
                   # (`casespace_policy_check.py`).
                   "casespace/scope.py",
                   "authz/admin.py", "sharing/service.py", "sharing/external.py", "orchestration/versions.py",
                   "admin/service.py", "scripts/authz_backfill.py", "scripts/backfill_notifications.py",
                   # A maintenance report over stored documents' types, run by
                   # hand with no principal at all, like the backfills above.
                   # It reads `document_type` and text and writes only
                   # `document_type`, never a record and never `legal_cases`.
                   "scripts/document_reclassify.py",
                   # Counts only, for staff diagnostics under an approved grant.
                   "support/service.py",
                   # Retention schedules and exports read document ROWS (never
                   # their chunks — that stays with documents/service.py), and
                   # both authorize per item first.
                   "retention/service.py", "exports/builder.py"}
    readers = set()
    for path in BACKEND.rglob("*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith(("scratchpad/", ".venv/")):
            continue
        if re.search(r"\bworkspace_document(s|_chunks)\b", path.read_text(encoding="utf-8", errors="replace")):
            readers.add(rel)
    s.check("private documents are read only by the modules that authorize (or count) them",
            readers <= DOC_READERS, sorted(readers - DOC_READERS))
    chunk_readers = {r for r in readers if "workspace_document_chunks" in (BACKEND / r).read_text(encoding="utf-8")}
    s.check("document chunks (the retrieval-shaped table) are read by the documents service and the matter scope",
            chunk_readers <= {"documents/service.py", "admin/service.py", "casespace/scope.py"},
            sorted(chunk_readers))
    # Inside casespace/, text leaves a pack only through render(), which is
    # what marks the job. A second way out would be a way round the routing.
    pack_source = (BACKEND / "casespace" / "context.py").read_text(encoding="utf-8")
    s.check("a context pack's text leaves it only through render(), which marks the job",
            pack_source.count("mark_matter_content(") == 1 and "def render(" in pack_source
            and pack_source.index("def render(") < pack_source.index("mark_matter_content("))

    # ------------------------------------------- static: the staff API is blind
    s.section("static: the internal API cannot read a customer's work")
    # The specifications' hardest rule is that administering the platform never
    # becomes a way to read a lawyer's matter, a client's contract or a
    # student's submission. A rule like that cannot be kept by review: it is
    # kept by making the code unable to do it, and checked mechanically here.
    #
    # The scan is driven by the routers themselves rather than a hand-kept
    # list, so a NEW staff router is covered the day it is written. Everything
    # mounted under /platform, and every module in those routers' packages, is
    # scanned.
    PLATFORM_PACKAGES = ("provisioning", "support", "product", "governance", "security",
                         "directory", "commercial", "operations", "trust", "comms",
                         "automation")
    # A module is part of the staff API if it serves ANY `/platform` path.
    #
    # This used to look only for `APIRouter(prefix="/platform`, which has a
    # hole and a false positive, and both showed up:
    #
    #   * **The hole.** `sharing/router.py` declares `APIRouter(tags=[…])` with
    #     no prefix and writes five `/platform/...` paths on the decorators
    #     themselves. It is part of the staff API by any honest reading, and
    #     this check — the one that exists to guarantee no staff module reads a
    #     tenant table — had never scanned it. The same blind spot made
    #     `acceptance_evidence.py` miss those five routes.
    #   * **The false positive.** Any file that merely *quotes* the pattern
    #     matched, which is how `scripts/acceptance_evidence.py` joined the
    #     roster after its docstring came to explain this very problem.
    #
    # So: only files that actually define routes, and matched on the full path
    # a decorator serves rather than on one spelling of the prefix.
    platform_routers = set()
    for path in BACKEND.rglob("*router*.py"):
        rel = path.relative_to(BACKEND).as_posix()
        if rel.startswith((".venv/", "scratchpad/", "scripts/")):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        prefixes = {m.group(1): m.group(2) or ""
                    for m in re.finditer(
                        r"^(\w+)\s*=\s*APIRouter\((?:[^)]*?prefix\s*=\s*\"([^\"]*)\")?[^)]*\)",
                        text, re.M | re.S)}
        for m in re.finditer(r"@(\w+)\.(?:get|post|put|patch|delete)\(\"([^\"]*)\"", text):
            router_name, route = m.group(1), m.group(2)
            if router_name in prefixes and f"{prefixes[router_name]}{route}".startswith("/platform"):
                platform_routers.add(rel)
                break
    s.check("the staff API is these eleven modules, and a new one would have to be named here",
            platform_routers == {"provisioning/router.py", "support/router.py",
                                 "product/router.py", "directory/router.py",
                                 "commercial/router.py", "operations/router.py",
                                 "trust/router.py", "governance/router.py",
                                 "comms/router.py", "automation/router.py",
                                 "sharing/router.py"},
            sorted(platform_routers))
    # `support/service.py` is the one module here that may name a tenant table
    # at all, and only to resolve a matter's id and to count — the states-and-
    # counts diagnostics a staff engineer sees under an approved grant. It is
    # already in DOC_READERS above; the content-column check below is what
    # holds it to counting.
    STAFF_TABLE_EXCEPTION = {"support/service.py"}
    CONTENT_COLUMNS = re.compile(r"\b(title|content|body|filename|file_name|summary|description)\b",
                                 re.IGNORECASE)
    staff_readers, staff_importers, content_reads = [], [], []
    for package in PLATFORM_PACKAGES:
        for path in (BACKEND / package).rglob("*.py"):
            rel = path.relative_to(BACKEND).as_posix()
            text = path.read_text(encoding="utf-8", errors="replace")
            code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
            for m in re.finditer(r"(FROM|JOIN|INTO|UPDATE)\s+" + TENANT_TABLES.pattern,
                                 code, re.IGNORECASE):
                if rel in STAFF_TABLE_EXCEPTION:
                    # Allowed to name the table; not allowed to select from it
                    # anything a person wrote. The window is the select list
                    # that leads into this FROM.
                    window = code[max(0, m.start() - 200):m.start()]
                    if CONTENT_COLUMNS.search(window):
                        content_reads.append(f"{rel}: {CONTENT_COLUMNS.search(window).group(0)}")
                    continue
                staff_readers.append(f"{rel}: {m.group(0)}")
            for m in re.finditer(r"^\s*((?:from|import)\s+Backend\.casespace\b[^\n]*)",
                                 code, re.MULTILINE):
                staff_importers.append(f"{rel}: {' '.join(m.group(1).split())}")
    s.check("no module behind the staff API reads a tenant workspace table",
            not staff_readers, staff_readers[:5])
    s.check("and none of them imports the package that reads a matter's content",
            not staff_importers, staff_importers[:5])
    s.check("the one that may name those tables selects counts and ids, never anything written in them",
            not content_reads, content_reads[:5])

    # `sharing` is deliberately NOT in PLATFORM_PACKAGES, and the reason is
    # worth stating because adding it would look like tightening the rule.
    #
    # The package is a customer feature: `external.py` and `service.py` select
    # `workspace_artifacts.content` and `workspace_documents.storage_path`
    # because an external recipient opening a document that was shared with
    # them is the entire point. Those reads are authorized by the share.
    #
    # But it also mounts five **staff** routes (`/platform/share-settings`,
    # `/platform/external-identities`, `/platform/shares/{uid}/extend`,
    # `/platform/external-identities/trial`) on its unprefixed router, which is
    # how they escaped the roster above for this long. Those five administer
    # *policy* — who may share, for how long — and must not reach a document.
    # So the assertion is scoped to the handlers, not the package.
    sharing_source = (BACKEND / "sharing/router.py").read_text(encoding="utf-8", errors="replace")
    platform_handlers: list[str] = []
    for m in re.finditer(r'@router\.(?:get|post|put|patch|delete)\("(/platform[^"]*)"',
                         sharing_source):
        start = m.end()
        nxt = sharing_source.find("\n@router.", start)
        handler = sharing_source[start:nxt if nxt > 0 else len(sharing_source)]
        code = "\n".join(line for line in handler.splitlines()
                         if not line.lstrip().startswith("#"))
        if re.search(r"(FROM|JOIN|INTO|UPDATE)\s+" + TENANT_TABLES.pattern, code, re.IGNORECASE):
            platform_handlers.append(m.group(1))
    s.check("the staff routes inside the sharing package administer policy, never a document",
            not platform_handlers, platform_handlers)
    # The registry describes the product. It has no business reading a matter.
    registry_source = "\n".join(
        (BACKEND / "product" / name).read_text(encoding="utf-8")
        for name in ("catalog.py", "service.py", "flags.py", "router.py"))
    # It *names* `Backend.casespace.router` as evidence that the matter module
    # exists — a string the registry checks with `find_spec`, which locates
    # without importing. Naming a module is not reading one, and the check is
    # written against the import so it says which it means.
    s.check("the product registry reads no workspace table and imports no matter module",
            not TENANT_TABLES.search(registry_source)
            and not re.search(r"^\s*(from|import)\s+Backend\.casespace\b",
                              registry_source, re.MULTILINE))

    # ------------------------------------------------------------ setup
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    erin = fx.user("Erin")
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    m1 = fx.matter(firm_a, alice, "Leak matter")
    m2 = fx.matter(firm_a, alice, "Other matter")
    fx.assign(firm_a, m1, bob, "drafter")
    fx.assign(firm_a, m1, carol, "drafter")
    art_open = fx.artifact(firm_a, alice, matter=m1)
    art_conf = fx.artifact(firm_a, alice, matter=m1, classification="confidential")
    art_m2 = fx.artifact(firm_a, alice, matter=m2)
    doc1 = fx.document(firm_a, alice, matter=m1)
    fx.document(firm_a, alice, matter=m2)
    A, B, C, E = (api.as_user(alice, firm_a), api.as_user(bob, firm_a), api.as_user(carol, firm_a),
                  api.as_user(erin, firm_b))

    # ------------------------------------------------------------ search
    s.section("search")
    case = fetch_one("SELECT id, case_uid FROM legal_cases ORDER BY id LIMIT 1")
    marker = f"zzleak{secrets.token_hex(4)}"
    with db_cursor(commit=True) as cur:
        for status in ("pending", "candidate", "approved"):
            cur.execute("INSERT INTO case_aliases (case_id, case_uid, alias_text, normalized_alias, status, source) "
                        "VALUES (%s, %s, %s, %s, %s, 'authz-leak-check') RETURNING id",
                        [case["id"], case["case_uid"], f"{marker} {status}", f"{marker} {status}", status])
            alias_ids.append(cur.fetchone()["id"])
    got = {x["label"] for x in B.get("/search/suggest", params={"q": marker}).json()["suggestions"]}
    s.check("suggestions show reviewed aliases only (never pending or candidate)",
            got == {f"{marker} approved"}, got)

    # ------------------------------------------------------------ counts
    s.section("counts")
    s.check("the intern's document count is zero though the firm has documents",
            C.get("/documents?count_only=true").json()["count"] == 0)
    s.check("the junior counts only the documents he may read",
            B.get("/documents?count_only=true").json()["count"] == 1)
    s.check("draft counts follow access (m2's draft is not counted)",
            B.get("/artifacts?count_only=true").json()["count"] == 2)
    s.check("matter counts follow access", C.get("/workspaces?count_only=true").json()["count"] == 1)
    s.check("another firm counts none of it", E.get("/artifacts?count_only=true").json()["count"] == 0)

    # `include=document_count` is one grouped query standing in for one
    # `?count_only=true&matter_uid=` request per matter. It therefore has to
    # agree with the request it replaces, matter for matter, for every caller --
    # a projection that counts rows the list itself would not show is a leak
    # that no amount of frontend care can undo.
    for who, label in ((B, "the junior"), (C, "the intern")):
        listed = who.get("/workspaces?include=document_count").json()["results"]
        s.check(f"{label}'s matter list carries a count for every matter it shows",
                all("document_count" in row for row in listed),
                [sorted(r) for r in listed[:1]])
        mismatched = []
        for row in listed:
            uid = row["matter_uid"]
            alone = who.get(f"/documents?count_only=true&matter_uid={uid}").json()["count"]
            if int(row["document_count"]) != int(alone):
                mismatched.append((uid, row["document_count"], alone))
        s.check(f"…and each one equals what {label} counts for that matter alone",
                not mismatched, mismatched)

    # The other direction: asking for the projection must not change WHICH
    # matters come back. It is built from the rows the list already returned, so
    # a join that widened or narrowed the list would show up here.
    for who, label in ((B, "the junior"), (C, "the intern"), (E, "another firm")):
        plain_uids = [r["matter_uid"] for r in who.get("/workspaces").json()["results"]]
        counted_uids = [r["matter_uid"] for r in
                        who.get("/workspaces?include=document_count").json()["results"]]
        s.check(f"asking for counts does not change what {label} can list",
                plain_uids == counted_uids, (plain_uids, counted_uids))
    s.check("another firm's list is empty, so there is nothing to count",
            E.get("/workspaces?include=document_count").json()["results"] == [])

    # An unknown include is ignored rather than guessed at, so a typo cannot
    # quietly turn a projection on or off.
    plain = B.get("/workspaces").json()["results"]
    s.check("a caller that does not ask gets no count",
            all("document_count" not in row for row in plain))
    s.check("an unknown include name is ignored",
            all("document_count" not in row
                for row in B.get("/workspaces?include=client_name_please").json()["results"]))

    # ------------------------------------------------------------ notifications
    s.section("notifications")
    from Backend.notifications import service as notes

    notes.notify("system", f"about m2 {marker}", organization_id=firm_a.id, user_id=bob.id,
                 entity_type="workspace_artifact", entity_uid=art_m2.uid)
    s.check("delivery re-checks access: nothing is written about a draft bob cannot open",
            fetch_one("SELECT count(*) AS n FROM notifications WHERE user_id = %s AND title LIKE %s",
                      [bob.id, f"%{marker}%"])["n"] == 0)
    execute("INSERT INTO notifications (organization_id, user_id, type, title, body, entity_type, entity_uid) "
            "VALUES (%s, NULL, 'system', %s, 'secret body', 'workspace_artifact', %s)",
            [firm_a.id, f"broadcast m2 {marker}", art_m2.uid])
    execute("INSERT INTO notifications (organization_id, user_id, type, title, body, entity_type, entity_uid) "
            "VALUES (%s, NULL, 'system', %s, 'secret body', 'workspace_artifact', %s)",
            [firm_a.id, f"broadcast conf {marker}", art_conf.uid])
    execute("INSERT INTO notifications (organization_id, user_id, type, title, body, entity_type, entity_uid) "
            "VALUES (%s, NULL, 'system', %s, 'plain body', 'workspace_artifact', %s)",
            [firm_a.id, f"broadcast open {marker}", art_open.uid])
    feed_b = B.get("/notifications").json()["results"]
    titles_b = [n["title"] for n in feed_b]
    s.check("a feed never shows a notification about something the reader cannot open",
            not any("broadcast m2" in t for t in titles_b), titles_b)
    s.check("a notification about a confidential draft shows a generic preview",
            any(n.get("redacted") and n["body"] != "secret body" for n in feed_b)
            and not any("broadcast conf" in t for t in titles_b), titles_b)
    s.check("an internal one is shown in full", any(t == f"broadcast open {marker}" for t in titles_b))
    s.check("the unread badge counts only what is shown", B.get("/notifications?count_only=true").json()["count"]
            == len(feed_b))
    fx.grant(firm_a, bob, effect="deny", verbs=["view"], resource=art_open)
    s.check("access revoked after delivery removes the notification from the feed",
            not any(n["title"] == f"broadcast open {marker}" for n in B.get("/notifications").json()["results"]))
    s.check("the owner (cleared for confidential? no — policy ceiling is 'internal') sees a generic preview too",
            any(n.get("redacted") for n in A.get("/notifications").json()["results"]))
    s.check("another firm's feed has none of it",
            not any(marker in n["title"] for n in E.get("/notifications").json()["results"]))

    # ------------------------------------------------------------ audit
    s.section("audit")
    E.get(f"/artifacts/{art_open.uid}")
    probe = fetch_one("SELECT organization_id, resource_id, reason_code FROM audit_events WHERE actor_id = %s "
                      "AND decision = 'DENY' ORDER BY id DESC LIMIT 1", [erin.id])
    s.check("a cross-firm probe is recorded in the prober's own context",
            probe is not None and probe["organization_id"] == firm_b.id, probe)
    s.check("…without the victim's resource id", probe is not None and probe["resource_id"] is None, probe)
    s.check("…and nothing is written into the victim's chain",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND actor_id = %s",
                      [firm_a.id, erin.id])["n"] == 0)
    s.check("the victim's audit log shows no trace of the prober",
            not any(e.get("actor_uid") == erin.uid for e in A.get("/org/audit?limit=200").json()["results"]))

    # ------------------------------------------------------------ errors and previews
    s.section("errors, previews and job lists")
    other = E.get(f"/workspaces/{m1.uid}")
    missing = E.get("/workspaces/00000000-0000-4000-8000-000000000001")
    s.check("an existing other-firm matter and a missing one answer byte-for-byte alike",
            other.status_code == missing.status_code == 404 and other.content == missing.content)
    s.check("…for drafts too", E.get(f"/artifacts/{art_open.uid}").content ==
            E.get("/artifacts/00000000-0000-4000-8000-000000000001").content)
    s.check("…for documents too", E.get(f"/documents/{doc1.uid}").content ==
            E.get("/documents/00000000-0000-4000-8000-000000000001").content)
    s.check("a refusal names no reason", all(k not in B.get(f"/workspaces/{m2.uid}").text
                                              for k in ("MATTER_ACCESS", "reason", "ETHICAL", "CONTEXT")))
    inv = A.post("/org/invitations", json={"email": fx.external_email("joiner"), "role": "intern"}).json()
    preview = api.anonymous().get(f"/invitations/{inv['link'].rsplit('/', 1)[1]}").json()
    s.check("an invitation preview carries no matters, members or address",
            set(preview) == {"organization", "role", "email_hint", "expires_at"}, preview)
    s.check("another firm's job list is its own", all(j.get("job_id") for j in E.get("/jobs?mine=false").json()["results"])
            and not fetch_all("SELECT 1 FROM orch_jobs WHERE organization_id = %s AND user_id = %s",
                              [firm_b.id, bob.id]))
    s.check("capabilities for an unreachable resource are 404, not a verb list",
            B.get(f"/authz/capabilities?resource_type=artifact&resource_uid={art_m2.uid}").status_code == 404)

    # ------------------------------------------------------------ AI paths
    s.section("AI and retrieval")
    from Backend.authz import engine
    from Backend.authz.principal import service_principal

    svc = service_principal("research", firm_a.id)
    s.check("a platform/service principal (prefetch, healing) reaches no tenant content",
            not any(engine.authorize(svc, "artifact.view", a).allowed for a in (art_open, art_conf))
            and engine.scope_sql(svc, "document", "view", "d")[0] == "FALSE")
    r = B.post("/drafting/generate", json={"title": "x", "instructions": "x", "draft_type": "research_memo",
                                           "matter_uid": m2.uid, "use_evidence": False})
    s.check("a draft cannot be generated into a matter the caller cannot reach",
            r.status_code == 404, (r.status_code, body(r)))
    sess_alice = fx.session(firm_a, alice)
    r = B.post("/drafting/generate", json={"title": "x", "instructions": "x", "draft_type": "research_memo",
                                           "matter_uid": m1.uid, "session_uid": sess_alice.uid,
                                           "use_evidence": False})
    s.check("…nor cite someone else's private research session", r.status_code == 404, (r.status_code, body(r)))
    r = C.post("/drafting/refine", json={"artifact_uid": art_conf.uid, "instruction": "shorten"})
    s.check("a refinement cannot read a draft above the caller's clearance", r.status_code == 404,
            (r.status_code, body(r)))
    r = E.post("/drafting/analyze", json={"artifact_uid": art_open.uid})
    s.check("analysis cannot read another firm's draft", r.status_code == 404)
    r = E.post("/drafting/export-pdf", json={"artifact_uid": art_open.uid})
    s.check("PDF export cannot render another firm's draft", r.status_code == 404, (r.status_code, body(r)))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    if alias_ids:
        execute("DELETE FROM case_aliases WHERE id = ANY(%s)", [alias_ids])
    execute("DELETE FROM notifications WHERE title LIKE %s", ["%zzleak%"])

s.finish(fx)
