"""An announcement can prove what it sent, and nothing more than that.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/comms_check.py

This suite spends most of its effort on the one thing a communications surface
gets wrong: claiming more than the channel can support.

* the only delivery states are `queued`, `sent` and `failed`, and the database
  itself refuses anything else;
* `delivered`, `bounced`, `complained`, `opened` and `clicked` appear **only**
  in the list of what cannot be known — never as a column and never as a zero;
* `sent` on the email channel is read back from `outbound_messages`, not from
  this system's own guess about what it queued.

And the things that make a mass message safe:

* the audience comes from platform facts only, never from a tenant's work;
* the `platform` organization is in nobody's audience;
* a person in two matching workspaces is one recipient;
* re-sending writes to nobody twice;
* a broad audience raises an approval bound to that count.

## About the tables

`schema/platform_comms.sql` is the user's to apply. If it is already applied
this suite uses the real tables and leaves them alone; if not, it applies the
file, runs, and drops what the file made. Self-cleaning either way.
"""
from __future__ import annotations

import ast
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import Fixture, Suite  # noqa: E402

from Backend.authz import registry as R, settings as platform_settings  # noqa: E402,F401
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.comms import announcements, templates  # noqa: E402
from Backend.comms.announcements import AnnouncementError  # noqa: E402
from Backend.comms.templates import TemplateError  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one, init_pool, table_exists  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_comms.sql"
TABLES = ("announcement_recipients", "announcements",
          "message_template_versions", "message_templates")


def staff(fx, user, *capabilities: str, role: str = "admin"):
    """A platform staff principal holding exactly the named capabilities.

    The role is what `engine` requires before it will look at a grant at all;
    the grant set is what it looks at. Both are needed, which is the point of
    the two being separate.
    """
    fx.platform_staff(user, role)
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def refused(sql: str, params=None) -> str | None:
    try:
        execute(sql, params or [])
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc).split("\n")[0]


def code_only(source: str) -> str:
    """Blank the docstrings, exactly, and keep the SQL.

    A regex over triple quotes also strips every query in these modules, which
    is how an earlier version of this check quietly stopped proving anything.
    """
    lines = source.splitlines()
    blank: set[int] = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
            continue
        body = getattr(node, "body", None)
        if body and isinstance(body[0], ast.Expr):
            first = body[0].value
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                blank.update(range(first.lineno - 1, (first.end_lineno or first.lineno)))
    return "\n".join(line for i, line in enumerate(lines)
                     if i not in blank and not line.lstrip().startswith("#"))


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("comms")
    fx = Fixture()
    init_pool()
    applied_here = False

    try:
        # -------------------------------------------------------------------
        s.section("static: the claim this package is allowed to make")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "comms" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("announcements", "templates", "router", "__init__")}
        stripped = {name: code_only(text) for name, text in sources.items()}
        joined = "\n".join(stripped.values())

        s.check("the only delivery states in the code are the three SMTP can report",
                announcements.DELIVERY_STATES == ("queued", "sent", "failed"))
        for word in ("delivered", "bounced", "complained", "opened", "clicked"):
            s.check(f"'{word}' is named only as something that cannot be known",
                    word in announcements.UNKNOWABLE)
        # These words appear in the schema file's own explanation of what
        # cannot be known, which is the point of that comment. What must not
        # exist is a *column or a state* carrying them — so the comments come
        # off before looking.
        schema_sql = "\n".join(
            line.split("--")[0] for line in SCHEMA.read_text(encoding="utf-8").splitlines())
        for word in ("delivered", "bounced", "complained", "opened", "clicked"):
            s.check(f"no column or state is called {word}",
                    not re.search(rf"\b{word}\b|\b{word}_at\b|'{word}'", schema_sql), word)
        s.check("the schema file has no column for an engagement metric",
                not re.search(r"\b(open_count|click_count|read_at|opened_at)\b", schema_sql))

        s.check("no module here reads a tenant table",
                not re.search(r"\bworkspace_\w+", joined),
                str(re.findall(r"\bworkspace_\w+", joined))[:200])
        s.check("…and none of them imports CaseSpace",
                "casespace" not in joined.lower())
        s.check("every audience is resolved by a query in this module, not by a caller",
                set(announcements._AUDIENCE_SQL) == set(announcements.AUDIENCES))
        s.check("every audience query excludes the platform organization",
                all("org_type <> 'platform'" in sql
                    for sql in announcements._AUDIENCE_SQL.values()))
        s.check("every audience query takes only active members of active accounts",
                all("m.status = 'active'" in sql and "u.status = 'active'" in sql
                    for sql in announcements._AUDIENCE_SQL.values()))
        s.check("the audience value is always a bound parameter",
                not re.search(r"audience_value\s*\}", stripped["announcements"]))

        # Every public action takes an actor and reaches a gate.
        for name in ("announcements", "templates"):
            tree = ast.parse(sources[name])
            for node in tree.body:
                if not isinstance(node, ast.FunctionDef) or node.name.startswith("_"):
                    continue
                args = [a.arg for a in node.args.args]
                if not args or args[0] != "actor":
                    continue
                body = "\n".join(sources[name].splitlines()[
                    node.lineno - 1:(node.end_lineno or node.lineno)])
                s.check(f"{name}.{node.name} reaches a capability gate",
                        "_require(" in body or "sensitive.gate(" in body
                        or "sensitive.perform(" in body)

        # -------------------------------------------------------------------
        s.section("templates are not a small language")
        # -------------------------------------------------------------------
        s.check("the placeholder list is short on purpose", len(templates.PLACEHOLDERS) <= 4)
        s.check("an unknown placeholder is found",
                templates._unknown("Hello {recipient_name}", "Your {matter_title} is ready")
                == ["matter_title"])
        s.check("…and a typo in a known one is found too",
                templates._unknown("{organisation_name}") == ["organisation_name"])
        s.check("nothing is evaluated — a substitution is a name swap",
                "eval(" not in joined and "exec(" not in joined
                and "format(" not in stripped["templates"])
        subject, body = templates.render("For {organization_name}",
                                         "Hello {recipient_name}, something changed.",
                                         recipient_name="Asha", organization_name="A Firm")
        s.check("render fills every name it allows",
                subject == "For A Firm" and body.startswith("Hello Asha,"))
        filled_subject, _ = templates.render("For {organization_name}", "x" * 20)
        s.check("…and an unsupplied value becomes words, never an empty gap",
                filled_subject == "For your workspace")

        catalogue = templates.transactional()
        s.check("the fixed text is shown", len(catalogue["results"]) > 10)
        s.check("…and every entry of it says it is not editable",
                catalogue["editable"] is False
                and all(r["editable"] is False for r in catalogue["results"]))

        # -------------------------------------------------------------------
        s.section("the permission is checked before the deployment is described")
        # -------------------------------------------------------------------
        nobody = staff(fx, fx.user("comms-nobody"), "platform.admin.view")
        for label, call in (
            ("drafting", lambda: announcements.draft(
                nobody, title="A title", body="A body long enough.",
                audience_kind="everyone")),
            ("sending", lambda: announcements.send(nobody, "00000000-0000-0000-0000-000000000000")),
            ("cancelling", lambda: announcements.cancel(
                nobody, "00000000-0000-0000-0000-000000000000", reason="Not needed after all.")),
            ("previewing", lambda: announcements.preview(
                nobody, audience_kind="everyone", audience_value=None)),
            ("creating a template", lambda: templates.create(
                nobody, key="a_key", name="A name", subject="A subject",
                body="A body long enough.")),
        ):
            err = Suite.raises(call)
            s.check(f"{label} without permission is refused on permission, not with a 501",
                    isinstance(err, AccessDenied), f"{type(err).__name__}: {err}")

        # -------------------------------------------------------------------
        if not table_exists("announcements"):
            s.section("the schema applies, twice, as the folder requires")
            execute(SCHEMA.read_text(encoding="utf-8"))
            applied_here = True
            s.check("the schema applies", table_exists("announcements"))
            execute(SCHEMA.read_text(encoding="utf-8"))
            s.check("…twice", table_exists("announcement_recipients"))
        else:
            s.section("the schema is already applied, so the real tables are used")
            s.check("tables present", True)

        # -------------------------------------------------------------------
        s.section("the database refuses what Python should never ask")
        # -------------------------------------------------------------------
        base = ("INSERT INTO announcements (title, body, audience_kind, audience_value, "
                "send_in_app, send_email, state) VALUES (%s, %s, %s, %s, %s, %s, %s)")
        s.check("an announcement with no channel is refused",
                refused(base, ["A title", "A body long enough.", "everyone", None,
                               False, False, "draft"]) is not None)
        s.check("`everyone` with a value is refused",
                refused(base, ["A title", "A body long enough.", "everyone", "law",
                               True, False, "draft"]) is not None)
        s.check("a sector audience with no value is refused",
                refused(base, ["A title", "A body long enough.", "sector", None,
                               True, False, "draft"]) is not None)
        s.check("an unknown audience is refused",
                refused(base, ["A title", "A body long enough.", "everybody", None,
                               True, False, "draft"]) is not None)
        s.check("a delivery state outside the three is refused",
                refused("INSERT INTO announcement_recipients (announcement_id, channel, state) "
                        "VALUES (1, 'email', 'delivered')") is not None)
        s.check("…including 'bounced'",
                refused("INSERT INTO announcement_recipients (announcement_id, channel, state) "
                        "VALUES (1, 'email', 'bounced')") is not None)

        # -------------------------------------------------------------------
        s.section("an audience is people, counted once, from platform facts")
        # -------------------------------------------------------------------
        sender = staff(fx, fx.user("comms-sender"),
                       "platform.comms.send", "platform.comms.read", "platform.admin.view")
        reader = staff(fx, fx.user("comms-reader"), "platform.comms.read")

        firm = fx.firm("A Comms Firm", owner=fx.user("comms-owner"))
        member = fx.user("comms-member")
        fx.member(firm, member)

        everyone = announcements._resolve("everyone", None)
        ids = [p["user_id"] for p in everyone]
        s.check("each person appears once", len(ids) == len(set(ids)))
        platform_rows = fetch_all(
            "SELECT id FROM organizations WHERE org_type = 'platform'")
        if platform_rows:
            platform_ids = {int(r["id"]) for r in platform_rows}
            s.check("nobody is reached inside the platform organization",
                    not ({p["organization_id"] for p in everyone} & platform_ids))
        else:
            s.check("there is no platform organization on this deployment to exclude", True)

        one_firm = announcements._resolve("organization", firm.uid)
        s.check("one workspace resolves to its own members",
                {p["organization_id"] for p in one_firm} == {firm.id},
                str({p["organization_id"] for p in one_firm}))
        s.check("…and includes the member who was added", member.id in
                {p["user_id"] for p in one_firm})

        shown = announcements.preview(reader, audience_kind="organization",
                                      audience_value=firm.uid)
        s.check("counting needs only comms.read", shown["recipient_count"] >= 2)
        s.check("…and says whether it would need a second person",
                shown["needs_approval"] is False
                and shown["approval_threshold"] == announcements.approval_threshold())

        err = Suite.raises(announcements._resolve, "by_matter_count", "3")
        s.check("an audience this system does not offer is refused",
                isinstance(err, AnnouncementError))

        # -------------------------------------------------------------------
        s.section("sending writes the list down, then delivers to it")
        # -------------------------------------------------------------------
        drafted = announcements.draft(
            sender, title="Scheduled maintenance this weekend",
            body="The service will be briefly unavailable on Saturday night.",
            audience_kind="organization", audience_value=firm.uid,
            send_in_app=True, send_email=False)
        s.check("a draft is a draft", drafted["state"] == "draft")

        sent = announcements.send(sender, drafted["uid"])
        s.check("sending reports what it attempted and wrote",
                sent["attempted"] >= 2 and sent["written"] == sent["attempted"],
                str(sent))
        s.check("…and ends as sent when nothing is left queued", sent["state"] == "sent")

        row = announcements.detail(drafted["uid"])
        s.check("the recipient count is written down", row["recipient_count"] >= 2)
        s.check("the in-app channel reports sent for everybody",
                row["delivery"]["in_app"]["sent"] == row["recipient_count"],
                str(row["delivery"]["in_app"]))
        s.check("the email channel reports nothing, because it was not chosen",
                sum(row["delivery"]["email"].values()) == 0)
        s.check("the evidence lists only the three states it can report",
                set(row["delivery"]["in_app"]) == set(announcements.DELIVERY_STATES))
        s.check("…and names what it cannot know rather than reporting zero",
                row["delivery"]["not_knowable"] == list(announcements.UNKNOWABLE))
        s.check("the note says what `sent` does and does not mean",
                "does not mean it arrived" in row["delivery"]["note"])

        wrote = fetch_one(
            "SELECT count(*) AS n FROM notifications n JOIN announcement_recipients r "
            "ON r.notification_id = n.id WHERE r.announcement_id = "
            "(SELECT id FROM announcements WHERE announcement_uid::text = %s)",
            [drafted["uid"]])
        s.check("every in-app delivery points at a notification row that exists",
                int(wrote["n"]) == row["recipient_count"], str(wrote))

        err = Suite.raises(announcements.send, sender, drafted["uid"])
        s.check("re-sending something already finished is refused outright",
                isinstance(err, AnnouncementError), f"{type(err).__name__}: {err}")

        # The property that matters is for a send interrupted halfway. Putting
        # it back to `sending` is what that looks like, and running again must
        # write to nobody twice — the frozen trigger allows the state to move,
        # because it is what the announcement *said* that is final.
        execute("UPDATE announcements SET state = 'sending', sent_at = NULL "
                "WHERE announcement_uid::text = %s", [drafted["uid"]])
        again = announcements.send(sender, drafted["uid"])
        s.check("finishing an interrupted send writes to nobody twice",
                again["attempted"] == 0, str(again))
        after = announcements.detail(drafted["uid"])
        s.check("…and the recipient list is unchanged",
                after["recipient_count"] == row["recipient_count"])
        s.check("…and it settles back to sent", after["state"] == "sent")

        # -------------------------------------------------------------------
        s.section("what has gone out is not editable")
        # -------------------------------------------------------------------
        s.check("the body of a sent announcement cannot be rewritten",
                refused("UPDATE announcements SET body = 'Something else entirely' "
                        "WHERE announcement_uid::text = %s", [drafted["uid"]]) is not None)
        s.check("…nor its audience",
                refused("UPDATE announcements SET audience_kind = 'everyone', "
                        "audience_value = NULL WHERE announcement_uid::text = %s",
                        [drafted["uid"]]) is not None)
        s.check("…nor the number of people it reached",
                refused("UPDATE announcements SET recipient_count = 1 "
                        "WHERE announcement_uid::text = %s", [drafted["uid"]]) is not None)
        s.check("who it went to is not editable",
                refused("UPDATE announcement_recipients SET email = 'elsewhere@example.test' "
                        "WHERE announcement_id = (SELECT id FROM announcements "
                        "WHERE announcement_uid::text = %s)", [drafted["uid"]]) is not None)
        err = Suite.raises(announcements.cancel, sender, drafted["uid"],
                           reason="Trying to unsend something.")
        s.check("something already sent cannot be cancelled",
                isinstance(err, AnnouncementError), f"{type(err).__name__}: {err}")

        # A draft, by contrast, is a draft.
        editable = announcements.draft(
            sender, title="A draft nobody has sent", body="Still being written.",
            audience_kind="organization", audience_value=firm.uid)
        s.check("a draft can still be rewritten",
                refused("UPDATE announcements SET body = 'Rewritten while a draft.' "
                        "WHERE announcement_uid::text = %s", [editable["uid"]]) is None)
        cancelled = announcements.cancel(sender, editable["uid"],
                                         reason="Decided not to send this one.")
        s.check("…and cancelled before it goes out", cancelled["state"] == "cancelled")

        # -------------------------------------------------------------------
        s.section("the email channel reports the mail row, not its own guess")
        # -------------------------------------------------------------------
        mail = announcements.draft(
            sender, title="A note sent by email", body="Something worth an email.",
            audience_kind="organization", audience_value=firm.uid,
            send_in_app=False, send_email=True) if announcements.outbox.smtp_configured() else None
        if mail is None:
            err = Suite.raises(
                announcements.draft, sender, title="A note sent by email",
                body="Something worth an email.", audience_kind="organization",
                audience_value=firm.uid, send_in_app=False, send_email=True)
            s.check("with no mail configured the email channel is refused, and says so",
                    isinstance(err, AnnouncementError) and "not configured" in str(err),
                    f"{type(err).__name__}: {err}")
            s.check("…and the in-app channel still works, so the surface is not dead",
                    announcements.summary()["channels"]["in_app"] is True)
            s.check("…and the summary reports mail as unavailable rather than working",
                    announcements.summary()["channels"]["email"] is False)
        else:
            announcements.send(sender, mail["uid"])
            detail = announcements.detail(mail["uid"])
            queued = fetch_one(
                "SELECT count(*) AS n FROM outbound_messages m "
                "JOIN announcement_recipients r ON r.message_uid = m.message_uid::text "
                "WHERE r.announcement_id = (SELECT id FROM announcements "
                "WHERE announcement_uid::text = %s)", [mail["uid"]])
            s.check("every email recipient points at a real outbound message",
                    int(queued["n"]) == detail["recipient_count"], str(queued))
            s.check("the reported states come from the mail rows",
                    sum(detail["delivery"]["email"].values()) == detail["recipient_count"],
                    str(detail["delivery"]["email"]))

        # -------------------------------------------------------------------
        s.section("templates keep every version")
        # -------------------------------------------------------------------
        err = Suite.raises(templates.create, sender, key="bad_one", name="Bad",
                           subject="Hello {matter_title}", body="A body long enough.")
        s.check("a template naming a placeholder this system cannot fill is refused",
                isinstance(err, TemplateError) and "not placeholders" in str(err),
                f"{type(err).__name__}: {err}")

        made = templates.create(sender, key="service_window", name="Service window",
                                subject="Planned work for {organization_name}",
                                body="Hello {recipient_name}, there is planned work.")
        s.check("a template starts at version 1", made["version"] == 1)
        revised = templates.revise(sender, "service_window",
                                   subject="Planned work for {organization_name}",
                                   body="Hello {recipient_name}, the window has moved.",
                                   reason="The maintenance window changed.")
        s.check("revising makes a new version", revised["version"] == 2)
        history = templates.detail("service_window")
        s.check("every version is kept", len(history["history"]) == 2)
        s.check("…and the current one is the latest", history["current_version"] == 2)
        s.check("a version is a record of what was said, not a draft",
                refused("UPDATE message_template_versions SET body = 'Rewritten.' "
                        "WHERE version = 1") is not None)
        s.check("the allowed placeholders travel with the template",
                set(history["placeholders"]) == set(templates.PLACEHOLDERS))

        err = Suite.raises(templates.create, sender, key="service_window", name="Again",
                           subject="A subject", body="A body long enough.")
        s.check("a key is claimed once", isinstance(err, TemplateError))

        # -------------------------------------------------------------------
        s.section("a broad audience needs a second person")
        # -------------------------------------------------------------------
        threshold = announcements.approval_threshold()
        s.check("the threshold is a setting, not a constant in the code",
                threshold == announcements.approval_threshold()
                and "approval_recipient_threshold" in SCHEMA.read_text(encoding="utf-8"))
        total = len(announcements._resolve("everyone", None))
        s.check(f"this deployment has {total} reachable people, "
                f"{'over' if total > threshold else 'under'} the threshold of {threshold}",
                True)
        broad = announcements.draft(
            sender, title="A message to everybody",
            body="Something that concerns every workspace.", audience_kind="everyone")
        shown = announcements.preview(reader, audience_kind="everyone", audience_value=None)
        s.check("under the threshold, no second person is asked for",
                shown["needs_approval"] is (total > threshold))
        s.check("…and the preview reports the threshold it compared against",
                shown["approval_threshold"] == threshold)

        # This deployment has few enough people that the broad path would never
        # be reached, so the threshold is lowered to reach it. That the gate
        # fires at all is the property worth proving; the number is a setting.
        execute("UPDATE platform_settings SET value = '1'::jsonb "
                "WHERE key = 'comms.approval_recipient_threshold'")
        s.check("the threshold is read from the setting, not cached from startup",
                announcements.approval_threshold() == 1,
                str(announcements.approval_threshold()))
        # `platform.comms.send` is not enough above the threshold: messaging
        # every customer is a different capability. `sender` does not hold it.
        err = Suite.raises(announcements.send, sender, broad["uid"])
        s.check("above the threshold, sending needs a capability send does not carry",
                isinstance(err, AccessDenied), f"{type(err).__name__}: {err}")
        s.check("…and the heavier key is the one the registry weighs",
                "platform.comms.broadcast" in R.PLATFORM_NEEDS_APPROVAL
                and "platform.comms.broadcast" in R.PLATFORM_STEP_UP
                and "platform.comms.send" not in R.PLATFORM_NEEDS_APPROVAL)
        # Holding it is still not enough: it carries step-up and a second
        # person, which is what stops a broadcast going out on one click.
        broadcaster = staff(fx, fx.user("comms-broadcaster"),
                            "platform.comms.send", "platform.comms.read",
                            "platform.comms.broadcast", "platform.admin.view")
        err = Suite.raises(announcements.send, broadcaster, broad["uid"])
        s.check("…and holding it still stops for step-up or a second person",
                err is not None and type(err).__name__ in
                ("StepUpRequired", "ApprovalRequired", "ApprovalError"),
                f"{type(err).__name__}: {err}")
        s.check("…and nobody was written to while it was stopped",
                int(fetch_one("SELECT count(*) AS n FROM announcement_recipients r "
                              "JOIN announcements a ON a.id = r.announcement_id "
                              "WHERE a.announcement_uid::text = %s",
                              [broad["uid"]])["n"]) == 0)
        execute("UPDATE platform_settings SET value = to_jsonb(%s::int) "
                "WHERE key = 'comms.approval_recipient_threshold'", [threshold])
        announcements.cancel(sender, broad["uid"], reason="Written only to test the gate.")

        # -------------------------------------------------------------------
        s.section("the summary is honest when nothing is configured")
        # -------------------------------------------------------------------
        summary = announcements.summary()
        s.check("the summary names every audience it offers",
                set(summary["audiences"]) == set(announcements.AUDIENCES))
        s.check("…and carries the note about what cannot be known",
                "not knowable here" in summary["note"])

    finally:
        # Remove this suite's own rows before the fixture removes its people,
        # so nothing is left pointing at them.
        try:
            if table_exists("announcements"):
                execute("DELETE FROM announcements WHERE title IN "
                        "('Scheduled maintenance this weekend', 'A draft nobody has sent', "
                        " 'A note sent by email', 'A message to everybody')")
            if table_exists("message_templates"):
                execute("DELETE FROM message_templates WHERE key = 'service_window'")
            execute("DELETE FROM outbound_messages WHERE kind = 'announcement'")
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup of this suite's rows: {type(exc).__name__})")
        fx.cleanup()
        if applied_here:
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            for function in ("fn_announcements_sent_is_final",
                             "fn_announcement_recipients_frozen",
                             "fn_message_template_versions_immutable"):
                execute(f"DROP FUNCTION IF EXISTS {function}() CASCADE")
            execute("DELETE FROM platform_settings WHERE key = "
                    "'comms.approval_recipient_threshold'")
            print("  (the schema was applied by this suite and has been removed again)")

    s.finish()


if __name__ == "__main__":
    main()
