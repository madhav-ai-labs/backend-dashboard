"""An account can always be erased, whatever it has touched.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/erasure_check.py

Every `platform_*` schema file carries columns like

    actor_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL

and PostgreSQL implements SET NULL as an **UPDATE** against the referencing
table. Anything refusing that update — an append-only trigger, a frozen column
list, or a CHECK pairing the column with another — makes the key unable to fire
and the account impossible to delete. The foreign key then states an intention
the rest of the schema silently defeats.

**Three real instances were found this way**, and the third is the one that
matters most: a privacy *erasure* request logged against an account with no
address snapshot left `privacy_has_a_subject` unsatisfiable, so the record of
the request was what prevented the erasure.

## Why it is empirical, and why the rows are written out by hand

A static scan of the same shape reported six findings and every one was a
correct observation about the schema and wrong about the behaviour: a frozen
trigger naming specific columns is not a blanket refusal, and a CHECK can be
satisfied by a snapshot the service always takes. Reasoning about this was
wrong twice, so this applies the real files and asks the database.

A *generic* row builder was tried first and failed on thirty tables' CHECK
constraints — reporting its own inability as a schema failure, which is worse
than not checking. So each row below is written out. The verbosity is the
point: a valid row for one of these tables is documentation of what the
constraints actually demand, and a constraint that changes breaks this file
loudly instead of being quietly skipped.

Self-cleaning: the sandbox schema is dropped whichever way this ends.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import Suite  # noqa: E402

from Backend.db import execute, fetch_all, fetch_one, init_pool  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema"
BOX = "erasure_check"

FILES = (
    # `platform_governance.sql` is first because the files after it reference
    # the tables it owns. It was excluded once, and the one bug that got past
    # this suite was inside it.
    "platform_governance.sql",
    "platform_registry.sql",
    "platform_commercial.sql",
    "platform_operations.sql",
    "platform_continuity.sql",
    "platform_privacy.sql",
    "platform_comms.sql",
    "platform_automation.sql",
)

STUBS = """
CREATE TABLE app_users (
    id BIGSERIAL PRIMARY KEY,
    user_uid UUID NOT NULL DEFAULT gen_random_uuid(),
    email TEXT, full_name TEXT, status TEXT NOT NULL DEFAULT 'active');
CREATE TABLE organizations (
    id BIGSERIAL PRIMARY KEY,
    org_uid UUID NOT NULL DEFAULT gen_random_uuid(),
    name TEXT, org_type TEXT NOT NULL DEFAULT 'firm');
CREATE TABLE teams (id BIGSERIAL PRIMARY KEY);
CREATE TABLE authz_roles (id BIGSERIAL PRIMARY KEY, key TEXT);
-- No `platform_roles` stub. That table is owned by platform_governance.sql,
-- and stubbing it made `CREATE TABLE IF NOT EXISTS` skip the real definition —
-- so the file failed to apply, was reported as unprobed, and the SET NULL trap
-- inside it went unseen. Only stub what these files do NOT own.
CREATE TABLE platform_settings (
    key TEXT PRIMARY KEY, value JSONB NOT NULL,
    updated_by BIGINT, updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW());
CREATE TABLE billing_payments (id BIGSERIAL PRIMARY KEY);
INSERT INTO organizations (name) VALUES ('A firm');
INSERT INTO billing_payments DEFAULT VALUES;
"""

#: Rows that have to exist before the probes can reference them.
PARENTS = [
    # No role row is inserted: `platform_governance.sql` seeds its own, so the
    # probes that need one select the seeded `MIN(id)` rather than creating a
    # second and colliding on the primary key.
    "INSERT INTO approval_requests (id, action, capability, payload, reason, impact_summary, "
    "requested_by, status, expires_at) VALUES (1, 'users.suspend', "
    "'platform.users.suspend', '{}'::jsonb, 'A reason long enough to be a sentence.', "
    "'An impact.', 1, 'requested', NOW() + INTERVAL '2 days')",
    "INSERT INTO incidents (id, title, created_by) "
    "VALUES (1, 'A title long enough', 1)",
    "INSERT INTO support_cases (id, subject, reporter_email, created_by) "
    "VALUES (1, 'A subject long enough', 'reporter@example.test', 1)",
    "INSERT INTO privacy_requests (id, kind, subject_email, due_at, logged_by) "
    "VALUES (1, 'access', 'subject@example.test', NOW() + INTERVAL '30 days', 1)",
    "INSERT INTO feature_flags (id, key, name) VALUES (1, 'area.thing', 'A flag')",
    "INSERT INTO announcements (id, title, body, audience_kind, send_in_app, state) "
    "VALUES (1, 'A title here', 'A body long enough.', 'everyone', TRUE, 'draft')",
    "INSERT INTO message_templates (id, key, name, current_version) "
    "VALUES (1, 'a_template', 'A template', 1)",
    "INSERT INTO billing_refunds (id, payment_id, organization_id, amount_paise, provider, "
    "mode, reason, requested_by, idempotency_key) VALUES (1, 1, 1, 100, 'razorpay', 'test', "
    "'A reason long enough to be a sentence.', 1, 'k-erasure')",
    "INSERT INTO service_objectives (id, name, metric, target, comparison, operation, "
    "window_days, minimum_samples, created_by) "
    "VALUES (1, 'An objective', 'job_success_rate', 99, 'at_least', 'search', 7, 10, 1)",
]

#: table, the SET NULL column, and a row that satisfies every constraint.
#: `{actor}` is the account this probe will erase.
PROBES: list[tuple[str, str, str]] = [
    # `{{}}` and not `{}`: these templates go through `str.format`, which reads
    # a bare `{}` as a positional placeholder and raises.
    ("approval_requests", "decided_by",
     "INSERT INTO approval_requests (action, capability, payload, reason, impact_summary, "
     "requested_by, decided_by, decided_at, status, expires_at) "
     "VALUES ('users.suspend', 'platform.users.suspend', '{{}}'::jsonb, "
     "'A reason long enough to be a sentence.', 'An impact.', 1, {actor}, NOW(), 'approved', "
     "NOW() + INTERVAL '2 days')"),
    ("approval_events", "actor_id",
     "INSERT INTO approval_events (approval_id, event, actor_id) "
     "VALUES (1, 'requested', {actor})"),
    # `grant_no_self_grant` is a same-row CHECK, so the granter cannot be the
    # holder — which is the rule, not an obstacle.
    # The holder is anchor one and the granter anchor two, because `user_id`
    # cascades and `granted_by` RESTRICTs — with either set to the account
    # being erased, the outcome says nothing about `revoked_by`.
    # `grant_no_self_grant` needs the two distinct, which is the rule itself.
    ("platform_capability_grants", "revoked_by",
     "INSERT INTO platform_capability_grants (user_id, capability, source, reason, granted_by, "
     "revoked_by, revoked_at) VALUES ((SELECT MIN(id) FROM app_users), "
     "'platform.users.read', 'direct', 'A reason long enough to be a sentence.', "
     "(SELECT MIN(id) + 1 FROM app_users), {actor}, NOW())"),
    ("platform_roles", "created_by",
     "INSERT INTO platform_roles (key, name, created_by) "
     "VALUES ('role_{actor}', 'A role', {actor})"),
    ("platform_role_capabilities", "granted_by",
     "INSERT INTO platform_role_capabilities (role_id, capability, granted_by) "
     "VALUES ((SELECT MIN(id) FROM platform_roles), 'platform.users.read', {actor})"),
    ("platform_staff_roles", "assigned_by",
     "INSERT INTO platform_staff_roles (user_id, role_id, assigned_by) "
     "VALUES (1, (SELECT MIN(id) FROM platform_roles), {actor})"),
    # `capabilities` is a TEXT[], and there is no `requested_by`.
    ("privilege_elevations", "approved_by",
     "INSERT INTO privilege_elevations (user_id, capabilities, reason, approved_by, "
     "approved_at, status, expires_at) "
     "VALUES (1, ARRAY['platform.users.read'], "
     "'A reason long enough to be a sentence.', {actor}, NOW(), 'active', "
     "NOW() + INTERVAL '2 hours')"),
    # `elevation_no_self_approval` needs the approver to differ from the
    # holder, so the approver is anchor two — the rule, not an obstacle.
    ("privilege_elevations", "revoked_by",
     "INSERT INTO privilege_elevations (user_id, capabilities, reason, approved_by, "
     "approved_at, revoked_by, revoked_at, status, expires_at) "
     "VALUES ((SELECT MIN(id) FROM app_users), ARRAY['platform.users.read'], "
     "'A reason long enough to be a sentence.', (SELECT MIN(id) + 1 FROM app_users), "
     "NOW(), {actor}, NOW(), 'revoked', NOW() + INTERVAL '2 hours')"),
    ("capability_state_events", "actor_id",
     "INSERT INTO capability_state_events (capability_key, to_state, actor_id) "
     "VALUES ('x.y', 'disabled_by_policy', {actor})"),
    ("platform_setting_versions", "changed_by",
     "INSERT INTO platform_settings (key, value, updated_by) "
     "VALUES ('probe.{actor}', '1'::jsonb, {actor})"),
    ("feature_flag_events", "actor_id",
     "INSERT INTO feature_flag_events (flag_id, event, actor_id) "
     "VALUES (1, 'created', {actor})"),
    ("billing_refund_events", "actor_id",
     "INSERT INTO billing_refund_events (refund_id, event, actor_id) "
     "VALUES (1, 'requested', {actor})"),
    ("billing_refunds", "decided_by",
     "INSERT INTO billing_refunds (payment_id, organization_id, amount_paise, provider, mode, "
     "reason, requested_by, decided_by, decided_at, status, idempotency_key) "
     "VALUES (1, 1, 100, 'razorpay', 'test', 'A reason long enough to be a sentence.', "
     "1, {actor}, NOW(), 'approved', 'k-refund-{actor}')"),
    ("complimentary_grants", "revoked_by",
     "INSERT INTO complimentary_grants (organization_id, plan_code, reason, granted_by, "
     "expires_at, revoked_by, revoked_at, outcome) VALUES (1, 'firm_monthly', "
     "'A reason long enough to be a sentence.', 1, NOW() + INTERVAL '30 days', {actor}, "
     "NOW(), 'superseded')"),
    ("incident_events", "actor_id",
     "INSERT INTO incident_events (incident_id, event, actor_id) "
     "VALUES (1, 'opened', {actor})"),
    ("support_case_notes", "actor_id",
     "INSERT INTO support_case_notes (case_id, note, actor_id) "
     "VALUES (1, 'A note long enough.', {actor})"),
    ("privacy_requests", "subject_user_id",
     "INSERT INTO privacy_requests (kind, subject_user_id, subject_email, due_at, logged_by) "
     "VALUES ('erasure', {actor}, 'kept@example.test', NOW() + INTERVAL '30 days', 1)"),
    ("privacy_requests", "logged_by",
     "INSERT INTO privacy_requests (kind, subject_email, due_at, logged_by) "
     "VALUES ('access', 'other@example.test', NOW() + INTERVAL '30 days', {actor})"),
    ("privacy_request_steps", "actor_id",
     "INSERT INTO privacy_request_steps (request_id, step, actor_id) "
     "VALUES (1, 'logged', {actor})"),
    ("announcements", "created_by",
     "INSERT INTO announcements (title, body, audience_kind, send_in_app, state, created_by) "
     "VALUES ('A title here', 'A body long enough.', 'everyone', TRUE, 'draft', {actor})"),
    ("announcements", "cancelled_by",
     "INSERT INTO announcements (title, body, audience_kind, send_in_app, state, "
     "cancel_reason, cancelled_by) VALUES ('A title here', 'A body long enough.', 'everyone', "
     "TRUE, 'cancelled', 'A cancel reason long enough.', {actor})"),
    ("announcement_recipients", "user_id",
     "INSERT INTO announcement_recipients (announcement_id, user_id, organization_id, email, "
     "channel, state) VALUES (1, {actor}, 1, 'kept@example.test', 'email', 'sent')"),
    ("message_template_versions", "changed_by",
     "INSERT INTO message_template_versions (template_id, version, subject, body, changed_by) "
     "VALUES (1, {actor}, 'A subject', 'A body long enough.', {actor})"),
    ("message_templates", "created_by",
     "INSERT INTO message_templates (key, name, created_by) "
     "VALUES ('t_{actor}', 'A template', {actor})"),
    ("automation_runs", "actor_id",
     "INSERT INTO automation_runs (step, pass_uid, trigger, actor_id, outcome) "
     "VALUES ('retention', gen_random_uuid(), 'manual', {actor}, 'ok')"),
    ("automation_controls", "changed_by",
     "INSERT INTO automation_controls (step, enabled, reason, changed_by) "
     "VALUES ('step_{actor}', FALSE, 'A reason long enough.', {actor})"),
    ("backup_records", "recorded_by",
     "INSERT INTO backup_records (target, status, started_at, finished_at, source, recorded_by) "
     "VALUES ('database', 'succeeded', NOW() - INTERVAL '1 hour', NOW(), 'manual', {actor})"),
    ("service_objectives", "created_by",
     "INSERT INTO service_objectives (name, metric, target, comparison, operation, window_days, "
     "minimum_samples, created_by) "
     "VALUES ('Objective number {actor}', 'queue_wait_p95_seconds', 30, 'at_most', NULL, 7, 10, {actor})"),
    ("restore_tests", "performed_by",
     "INSERT INTO restore_tests (performed_at, outcome, notes, performed_by) "
     "VALUES (NOW(), 'succeeded', 'A note long enough to be a sentence.', {actor})"),
    ("capability_registry", "state_changed_by",
     "INSERT INTO capability_registry (key, name, declared_state, state_changed_by) "
     "VALUES ('probe.{actor}', 'A capability', 'available', {actor})"),
    ("feature_flags", "created_by",
     "INSERT INTO feature_flags (key, name, created_by) "
     "VALUES ('area.made{actor}', 'A flag', {actor})"),
    ("feature_flags", "updated_by",
     "INSERT INTO feature_flags (key, name, updated_by) "
     "VALUES ('area.changed{actor}', 'A flag', {actor})"),
    ("feature_flag_targets", "created_by",
     "INSERT INTO feature_flag_targets (flag_id, scope, organization_id, created_by) "
     "VALUES (1, 'organization', 1, {actor})"),
    ("incidents", "created_by",
     "INSERT INTO incidents (title, created_by) VALUES ('A title long enough', {actor})"),
    ("incidents", "owner_user_id",
     "INSERT INTO incidents (title, created_by, owner_user_id) "
     "VALUES ('A title long enough', 1, {actor})"),
    ("support_cases", "created_by",
     "INSERT INTO support_cases (subject, reporter_email, created_by) "
     "VALUES ('A subject long enough', 'reporter@example.test', {actor})"),
    ("support_cases", "owner_user_id",
     "INSERT INTO support_cases (subject, reporter_email, created_by, owner_user_id) "
     "VALUES ('A subject long enough', 'reporter@example.test', 1, {actor})"),
    ("support_cases", "reporter_id",
     "INSERT INTO support_cases (subject, reporter_email, reporter_id, created_by) "
     "VALUES ('A subject long enough', 'reporter@example.test', {actor}, 1)"),
]


def declared_targets() -> set[tuple[str, str]]:
    """Every (table, column) in these files that declares ON DELETE SET NULL."""
    out: set[tuple[str, str]] = set()
    for name in FILES:
        path = SCHEMA / name
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(
                r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\n\);", text, re.DOTALL):
            table, body = match.group(1), match.group(2)
            for col in re.finditer(
                    r"^\s*(\w+)\s+BIGINT[^,\n]*REFERENCES app_users\(id\)[^,\n]*"
                    r"ON DELETE SET NULL", body, re.MULTILINE):
                out.add((table, col.group(1)))
    return out


def main() -> None:
    s = Suite("erasure")
    init_pool()
    execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")
    execute(f"CREATE SCHEMA {BOX}")
    try:
        execute(f"SET search_path TO {BOX}")
        execute(STUBS)
        applied, unprobed = [], []
        for name in FILES:
            path = SCHEMA / name
            if not path.exists():
                unprobed.append(f"{name} (not on disk)")
                continue
            try:
                execute(f"SET search_path TO {BOX}")
                execute(path.read_text(encoding="utf-8"))
                applied.append(name)
            except Exception as exc:  # noqa: BLE001
                unprobed.append(f"{name} ({str(exc).splitlines()[0][:70]})")

        s.section("the platform schema files, applied into a sandbox")
        s.check(f"all {len(FILES)} files applied", len(applied) == len(FILES),
                unprobed or applied)

        execute(f"SET search_path TO {BOX}")
        # Two anchors: some probes need a holder and a granter that are both
        # somebody other than the account being erased.
        execute("INSERT INTO app_users (email) VALUES ('anchor@example.test'), "
                "('anchor-two@example.test')")
        for statement in PARENTS:
            execute(f"SET search_path TO {BOX}")
            execute(statement)
        # An explicit `id = 1` does not advance a BIGSERIAL sequence, so the
        # next default-id insert collides on the primary key. Six probes failed
        # that way before this line existed.
        for table in ("incidents", "support_cases", "privacy_requests", "feature_flags",
                      "announcements", "message_templates", "billing_refunds",
                      "service_objectives", "approval_requests"):
            execute(f"SET search_path TO {BOX}")
            execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), "
                    f"(SELECT COALESCE(MAX(id), 1) FROM {table}))")

        # Every declared target must be probed. A column nobody exercises is
        # exactly where the next one of these bugs hides, so an unlisted one
        # fails rather than passing by omission.
        s.section("every column that declares SET NULL is probed")
        declared = declared_targets()
        probed = {(t, c) for t, c, _ in PROBES}
        missing = sorted(declared - probed)
        s.check(f"{len(probed)} probes cover all {len(declared)} declared columns",
                not missing, missing)
        stale = sorted(probed - declared)
        s.check("…and no probe names a column the schema no longer has", not stale, stale)

        s.section("an account that appears in a table can still be erased")
        for table, column, template in PROBES:
            execute(f"SET search_path TO {BOX}")
            execute("INSERT INTO app_users (email) VALUES ('leaver@example.test')")
            actor = int(fetch_one(
                f"SELECT id FROM {BOX}.app_users ORDER BY id DESC LIMIT 1")["id"])
            try:
                execute(f"SET search_path TO {BOX}")
                execute(template.format(actor=actor))
            except Exception as exc:  # noqa: BLE001
                s.check(f"{table}.{column} — a row could be written", False,
                        str(exc).splitlines()[0][:150])
                continue
            try:
                execute(f"SET search_path TO {BOX}")
                execute(f"DELETE FROM app_users WHERE id = {actor}")
            except Exception as exc:  # noqa: BLE001
                s.check(f"{table}.{column} releases the erased account", False,
                        str(exc).splitlines()[0][:170])
                continue
            s.check(f"{table}.{column} releases the erased account", True)
            left = fetch_one(
                f"SELECT count(*) AS n FROM {BOX}.{table} WHERE {column} IS NULL")
            s.check(f"…and {table}'s row stayed behind with no actor", int(left["n"]) >= 1)
    finally:
        execute("SET search_path TO public")
        execute(f"DROP SCHEMA IF EXISTS {BOX} CASCADE")

    s.finish()


if __name__ == "__main__":
    main()
