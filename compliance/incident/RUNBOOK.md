# Incident runbook

What to do when something has gone wrong with confidential data or with access to it. It is written
around the switches this system actually has. `playbooks.md` has the step lists for five specific
incidents; this file has what every one of them needs first.

**Status: written, never rehearsed.** Every `UNASSIGNED` below is a decision nobody has made yet. A
runbook with no named owner and no rehearsal is a document, not a capability (risk register CERT-002,
CERT-009).

## 1. People

| Role | Who | How to reach them |
|---|---|---|
| Incident owner (decides, and decides who is told) | UNASSIGNED | UNASSIGNED |
| Engineering lead for the incident | UNASSIGNED | UNASSIGNED |
| Counsel (notification duties, customer contracts) | UNASSIGNED | UNASSIGNED |
| Customer contact | UNASSIGNED | UNASSIGNED |

Where an incident is reported by a customer or a member of staff: UNASSIGNED (risk register INS-010).

## 2. Severity

From the risk register's own levels. The response targets are for the incident owner to set.

| Level | What it is | Owner | First response within | Escalate to |
|---|---|---|---|---|
| SEV-0 | Active cross-workspace access, or a credential in active use by someone else. | UNASSIGNED | UNASSIGNED | UNASSIGNED |
| SEV-1 | Confirmed exposure of confidential or personal customer data. | UNASSIGNED | UNASSIGNED | UNASSIGNED |
| SEV-2 | One account compromised, or a security control failed, with no confirmed wider exposure. | UNASSIGNED | UNASSIGNED | UNASSIGNED |
| SEV-3 | A vulnerability with no known exploitation. | UNASSIGNED | UNASSIGNED | UNASSIGNED |
| SEV-4 | A minor defect or an informational event. | UNASSIGNED | UNASSIGNED | UNASSIGNED |

Not every event is an incident. One refused request, an expired link being tried, a blocked upload: these
are events, and the audit stream already has them. An incident is when a control did not hold.

Whether an incident must be reported to a regulator or to a customer, and by when, is counsel's
decision. Nothing in this file decides it.

## 3. Before changing anything: keep the evidence

Remediation destroys evidence. Do these first, in this order.

1. **Write down the time** (UTC) and what was seen. Start a timeline and keep adding to it.
2. **Place a legal hold** on any matter involved, so nothing in it can be deleted or purged while the
   incident is open: Settings → Retention & holds → Place a hold, or `POST /org/legal-holds`.
3. **Note the request reference** from any error a user saw. It is the `X-Request-ID` of the request and
   the `correlation_id` on every audit event that request wrote.
4. **Check the audit stream has not been altered**: `GET /orchestration/audit/verify` walks the hash
   chain. Record the result.
5. **Copy what the incident needs, and only that.** Audit events are metadata by design; do not pull
   customer documents into the incident file to "have them".

## 4. The switches

Each of these exists today. "Restart" means the API process must be restarted for it to take effect.

| To do this | Use this | Effect |
|---|---|---|
| Stop one person | Suspend their membership: `POST /org/members/{user_uid}/status` | Refused on their next request. |
| End a person's sessions | They: Settings → Security. Otherwise set `revoked_at` on their `auth_sessions` rows. | Signed out everywhere. There is no administrator route for this yet. |
| Stop one workspace | `POST /org/lifecycle` with `suspended` | All content refused; its owner can still export and read the audit log. |
| Stop a member of platform staff | Delete their `platform_staff` row | No platform capability on their next request. |
| End support access | Revoke the grant in the platform console | Ends at once. |
| Stop sharing from a workspace | `PATCH /org/policy` with `external_sharing_enabled: false`; revoke links: `POST /shares/{uid}/revoke` | No new links; a revoked link stops opening. |
| Stop exports from a workspace | `PATCH /org/policy` with `export_enabled: false` | No new exports. Existing files expire on their own date. |
| Stop a running job | `POST /jobs/{job_uid}/cancel` | A cancelled job commits nothing. |
| Stop all background work | `ORCHESTRATION_WORKERS_ENABLED=false`, restart | Queued work stays queued and is not lost. |
| Stop anything leaving for an outside model | `EXTERNAL_LLM_ENABLED=false`, restart; or remove `external_llm` from the workspace's settings | The local model is still used. |
| Stop all AI generation | `ENABLE_LLM=false`, restart | Search and evidence still work. |
| Stop new accounts | `ALLOW_REGISTRATION=false`, restart | Existing accounts are unaffected. |
| Stop housekeeping (so nothing is purged mid-incident) | `MAINTENANCE_INTERVAL_SECONDS=0`, restart | Due deletions, account removals, export expiry and record pruning pause. |
| Rotate the database password | `python Backend/scripts/rotate_db_password.py --apply` (see `../credential_rotation.md`) | Anything else that connects as the same role fails at its next connection until it is given the new password from `Backend/.env`. |
| Let an account in without its confirmation code (mail is down) | `python Backend/scripts/verify_email.py --email … --apply` | One account is recorded as confirmed by an operator; audited. |

Things there is **no** switch for, which an incident may need: rotating the payment provider's keys or
the mail relay's password (done at the provider, then in the environment); taking the API off the
network (infrastructure); restoring from a backup (not described in these repositories).

## 5. Finding out what happened

The audit stream (`audit_events`) answers who did what to what, when, and with which request.

- By request: `correlation_id = '<the reference>'`.
- By person: `actor_id`, or `target_user_id` for things done to them.
- By workspace and time: `organization_id` and `created_at`.
- Refusals: `decision = 'DENY'`, with `reason_code` saying why.
- The events an incident usually turns on: `AUTH_LOGIN`, `AUTH_LOGIN_FAILED`, `PASSWORD_CHANGED`,
  `MFA_DISABLED`, `SESSION_REVOKED`, `PERMISSION_CHANGED`, `EXPORT_CREATED`, `EXTERNAL_DOWNLOADED`,
  `EXTERNAL_LLM_TRANSFER`, `DATA_DELETION_REQUESTED`, `RESOURCE_PURGED`, and `document.download` actions.
- A workspace's administrators can read their own from Settings → Audit (`GET /org/audit`).

What the audit stream does not have: host, network and database-server logs. Where those are, and how
long they are kept, is not described in these repositories.

## 5a. Is anything stuck? The three message queues

`GET /platform/operations/messaging` (capability `platform.incidents.read`) answers it in one read:
every queue's depth, **age** and failures, every provider's state, and a `needs_attention` list of
sentences. `operations/messaging.py` is the implementation.

| queue | table | drained by |
|---|---|---|
| email | `outbound_messages` | `outbound_delivery` |
| client updates | `notification_deliveries` | `client_deliveries` |
| webhooks | `webhook_deliveries` | `webhook_delivery` |

**Read the age, not the depth.** A queue 400 deep is a busy hour or a dead relay and the number is
identical; the age of the oldest waiting row tells them apart. `stalled` is true past 15 minutes
(`messaging.STALL_SECONDS`), and the one thing it almost always means is that the maintenance clock is
not running — check `MAINTENANCE_INTERVAL_SECONDS` first, before anything subtler.

> On a developer machine the email queue is stalled by design and is not a fault: `SMTP_HOST` is
> unset, so `messaging/outbox.py` skips the drain and mail accumulates. `providers[].configured`
> is how you tell "never going to send" from "stopped sending". At the time of writing this
> database holds 51 queued messages whose oldest is 61 days old, every one of them for that reason.

**Three states are not failures and are counted separately.** Do not chase them:

- `suppressed` — the five-condition gate refused (no consent, classification too high, policy off);
- `refused` — the SSRF guard rejected the webhook address, or no signing key is set. Terminal, not
  retried, and the fix is the endpoint, not the delivery;
- `cancelled` — a lawyer stopped it inside the hold window.

**What gave up**: `GET /platform/operations/messaging/dead-letters`, across all three queues.
**Why**: `GET /platform/operations/messaging/failing?window_minutes=` groups by error class and by
tenant — one class everywhere is a provider or the deployment; every class for one tenant is that
tenant's own configuration.

**Putting one back**: `POST /platform/operations/messaging/{queue}/{uid}/retry` with a reason of at
least ten characters (capability `platform.jobs.retry`, audited as `PLATFORM_DELIVERY_RETRIED`). One at
a time, deliberately: a queue that failed for a real reason — a withdrawn consent, an endpoint that is
now somebody else's address — would send every one of those again under a "retry all".

**None of these surfaces carries content.** No recipient, no subject, no body, no rendered slots, no
webhook payload, no matter. Error *class* only. To establish what a message actually said you need
playbook 6's route, which reads the delivery row itself and is a different authorisation.

## 6. The evidence package

For a serious incident, keep (from the risk register, section 7):

    incident id · timeline · affected services · affected workspaces · affected resources ·
    authentication events · authorization events · download events · admin actions ·
    deployment history · relevant logs · cloud audit events · provider notifications ·
    patch details · customer/contract assessment · regulatory assessment · remediation ·
    regression test

Identifiers and counts, not customer content.

## 7. Closing

An incident is closed when: the cause is fixed; a check suite fails without the fix and passes with it
(`Backend/scratchpad/`); the affected customers have been told what counsel decided they must be told;
any hold placed for the incident has been reviewed; and this runbook has been corrected where it was
wrong.
