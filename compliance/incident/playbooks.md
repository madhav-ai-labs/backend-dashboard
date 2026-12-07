# Incident playbooks

Five specific incidents, from the risk register's sections 29 to 33, with each step tied to what this
system can actually do. Read `RUNBOOK.md` first: every playbook starts with its section 3 (keep the
evidence) and uses its section 4 (the switches).

None of these has been rehearsed.

## 1. Cross-tenant leak

Someone saw, or could have seen, another workspace's material.

1. **Contain.** Suspend the account that reached it (`POST /org/members/{user_uid}/status`). If the
   route itself is at fault and still live, suspend the affected workspace (`POST /org/lifecycle`) or
   take the API down; there is no per-route switch.
2. **Stop background work** if a job could repeat it: `ORCHESTRATION_WORKERS_ENABLED=false`, restart.
3. **Preserve.** Legal hold on the matters involved; verify the audit chain; record the request
   references.
4. **Scope it.** In `audit_events`, every `ALLOW` decision by the actor outside their own
   `organization_id`, and every list or count they requested. A cross-workspace read that the engine
   allowed is the incident; one it refused is an event.
5. **End sessions** for the accounts involved.
6. **Fix the authorization.** Every read goes through `authz/engine.py`; a leak means a path that did
   not ask it, or asked with the wrong resource.
7. **Decide who must be told.** Counsel.
8. **Add the regression.** `authz_leakage_check.py` holds the leak tests and the static scan that stops
   corpus and AI modules reading workspace tables. A leak that got past it is a missing case there.

There is no index to rebuild: private work is in no search or vector index.

## 2. Data sent to a model provider that should not have been

1. **Close the route.** `EXTERNAL_LLM_ENABLED=false` and restart. The local model keeps working.
2. **Stop the queue** if jobs are still running against the provider: cancel them
   (`POST /jobs/{job_uid}/cancel`) or stop the workers.
3. **Revoke the provider's key** at the provider if it may be compromised, and remove
   `LLM_FALLBACK_API_KEY`.
4. **Establish exactly what left.** Every transfer wrote an `EXTERNAL_LLM_TRANSFER` audit event before
   the request was sent: who, which workspace, which provider, what class of data, and a hash of what was
   sent. The prompt itself is in the job's `payload` until the job record is emptied (30 days by
   default) — set `MAINTENANCE_INTERVAL_SECONDS=0` first so housekeeping does not empty it mid-incident.
5. **Establish which matters.** From the jobs' `matter_id` and payloads.
6. **Check the provider's retention and training terms**, and ask for deletion if they allow it. Nothing
   here can make a provider forget.
7. **Decide who must be told.** Counsel, and the customer's contract.
8. **Fix the routing.** `llm/governance.py` is the only place that decides a prompt may leave. A leak
   means a call that did not go through it, or an authorization recorded for a workspace that did not
   give one.
9. **Add the regression** to `orchestration_trust_check.py`.

Uploaded documents are never in a prompt, so they cannot be what leaked this way; what can leak is what
a user typed and the text of a draft.

## 3. Stored files exposed

The risk register's "public bucket". Here files are on the server's own disk under `STORAGE_DIR` and are
served only by authorized routes, so exposure means the storage folder was served directly (a web server
or share misconfigured in front of it) or a route's check failed.

1. **Close it.** Remove whatever is serving the folder. This is infrastructure.
2. **Preserve** the access logs of whatever served it. The application's audit stream will show nothing,
   because the application was not asked.
3. **Work out the exposure period** from those logs.
4. **Enumerate what was reachable.** Files are under `storage/uploads/<organization id>/`, named by a
   digest and a random suffix; `workspace_documents.storage_path` maps each back to its document,
   matter and workspace. Also `storage/exports/` and `storage/avatars/`.
5. **Classify** by each document's `classification` and matter.
6. **Rotate** anything that was readable from the same place, starting with `Backend/.env` if the
   storage folder is beside it: the database password with `scripts/rotate_db_password.py`
   (`../credential_rotation.md`), the others at their providers.
7. **Expire exports**: any file in `storage/exports/` that was reachable is a copy of a workspace.
8. **Decide who must be told.** Counsel.
9. **Add a check** that the storage folder is not reachable from outside. That check belongs to the
   deployment; nothing in these repositories can make it.

If storage moves to an object store, this playbook must be rewritten for it (risk register section K).

## 4. Stolen session, or a stolen platform account

1. **End the sessions.** Set `revoked_at` on the account's `auth_sessions` rows. For platform staff, also
   delete their `platform_staff` row until the account is recovered.
2. **Change what the account could change.** Its password and two-factor. If the account was staff:
   anything it could have set in the platform console — plan versions, contracts, share settings, support
   grants.
3. **Rotate secrets** the account could read. The platform console shows no secret; environment
   variables are only reachable from the host.
4. **Review what it did.** `audit_events` by `actor_id` for the period. Platform actions are in the
   platform workspace's chain; support reads are in `support_access_events`.
5. **Freeze exports** it created: set `expires_at` to now on its `export_jobs` rows; the sweep removes the
   files.
6. **Identify affected customers** from the organizations those events name.
7. **Preserve** the above before correcting any of it.
8. **Fix what let it happen.** Platform staff must already have two-factor (`PLATFORM_REQUIRE_2FA`); if
   this account did not, that setting was off.

## 5. Malicious upload

A file that crashed, hung or tried to exploit the parser.

1. **Quarantine.** Find the document (`workspace_documents`, by uploader and time) and place a legal
   hold on it so it is neither deleted nor lost; do not open it on a workstation.
2. **Stop processing** if exploitation is suspected: `ORCHESTRATION_WORKERS_ENABLED=false`, restart.
   Extraction runs in a child process that is killed at `EXTRACT_TIMEOUT_SECONDS`, with none of the API's
   environment — but as the same operating-system user, with no container around it.
3. **Identify the parser.** PDF: `pypdf`. Word: `python-docx` (over `lxml`). Versions are in
   `requirements.lock`.
4. **Patch**, and regenerate the lock and the bill of materials (`compliance/tools/build_sbom.py`).
5. **Check for lateral movement** on the host. The child has no database credentials in its
   environment, but it can read what its user can read, including `Backend/.env` on disk.
6. **Check what it produced.** The document's `extracted_text`, its chunks and its
   `metadata.document_intelligence`.
7. **Keep the original** as evidence, under the hold.
8. **Add the file as a fixture** to `upload_safety_check.py`, which already holds the page flood, the zip
   bomb and the type-confusion cases.

## 6. A client was told the wrong thing, or the wrong client was told

The one failure mode this product creates by sending anything outward at all: a message about a matter
reached a person who should not have had it, or reached the right person saying something untrue. Either
is a confidentiality event and may be a professional one for the advocate, so it is not only an
engineering incident.

**Stop first, establish second.** The hold window is five minutes by default; by the time anyone reports
this, the message has gone.

1. **Stop the channel for that workspace.** Set `client_messaging_enabled` to `false` in the
   organization's policy (`PATCH /authz/policy`, or `org_policies.settings`). It takes effect on the next
   dispatch pass, and every gate re-reads policy at send — nothing already queued will go.
   To stop it platform-wide, set `MAINTENANCE_INTERVAL_SECONDS=0` and restart: that stops the clock, and
   with it `client_events`, `client_deliveries` and `outbound_delivery`.
2. **Stop anything still in flight.**
   `UPDATE notification_deliveries SET state = 'cancelled', suppression_reason = 'event_cancelled'
    WHERE state IN ('scheduled','queued','processing') AND organization_id = <id>;`
   and for email specifically, `UPDATE outbound_messages SET status = 'failed', last_error = 'incident'
   WHERE status = 'queued' AND kind = 'client_update' AND organization_id = <id>;`
   Queued mail has not been sent — `messaging/outbox.py` only marks `sent` after a server accepted it.
3. **Establish exactly what left, and to whom.** `notification_deliveries` holds one row per recipient
   per channel with its `state`, `submitted_at`, `template_key` and `template_version`;
   `delivery_attempts` holds each attempt's result; `outbound_messages` holds the address, subject and
   body until the 30-day prune. **Set `MAINTENANCE_INTERVAL_SECONDS=0` before anything else if the
   message is near that age** — the pruner runs on the same clock.
4. **Establish what it said.** The body is reproducible exactly: `template_key` plus
   `template_version` plus `rendered_slots` on the delivery row. Do not reconstruct it from the current
   template — a template may have changed since.
5. **Work out which of the five gate conditions failed.** `client_comms/policy.py::evaluate` is the only
   thing that decides, and `suppression_reason` records every refusal, so a message that went out means
   all five passed. In order of likelihood:
   - the **wrong client** is recorded on the matter (`matter_clients`), or an address was mistyped —
     the most likely cause by a wide margin, and not a code fault;
   - a **stale address**: the client's email changed outside the product. `clients.update` withdraws
     consent for a changed address precisely so this stops, but a correction made directly in SQL
     bypasses that;
   - the matter's **classification** was lower than its contents warranted, so the ceiling let it
     through. Classification is the whole external gate; check `workspace_matters.classification`;
   - **consent** was recorded against the wrong client, or by someone who misunderstood the question;
   - a **code fault** in the gate. Least likely, most serious: `client_comms_check.py` asserts each
     condition independently.
6. **Correct the client, do not rewrite the record.** Emit a correction — a new event with
   `corrects_event_id` pointing at the original. `events.supersede` only touches rows that have not gone
   out, deliberately: the client *was* told the first thing, and a record that denied it would be a lie.
   If the correction itself is sensitive, telephone instead and record that in the matter.
7. **Decide who must be told.** The advocate whose client it is, first and immediately — it is their
   professional relationship. Then counsel, on whether this is reportable: a personal-data breach has a
   72-hour clock under the DPDP Rules, and whether this is one is a question of law, not of engineering.
   `regulatory_watch.md` is where the answer is recorded.
8. **Do not delete the evidence.** The delivery rows, the attempts and the consent history are what
   establish what happened and what authorised it. Place a legal hold on the matter if deletion is
   scheduled.
9. **Add the case to `client_comms_check.py`.** Every incident here should become an assertion that
   would have refused it.

**If a messaging vendor is the cause** — a provider sent to the wrong number, or leaked message content:
there is no WhatsApp or SMS provider configured in this repository today, so the only vendor in this path
is the SMTP relay listed in `processors.json`. Its entry records what it receives. Treat it as playbook 2
from step 6 onward: establish what the vendor holds, ask for deletion if their terms allow, and record
that nothing here can make a provider forget.

## 7. A firm's events went to the wrong endpoint, or the signing key is exposed

Two incidents, kept together because the first is common and the second is rare and far worse.

### 7a. Events reaching an endpoint that is no longer the firm's

A registered https address stops being the firm's: a domain lapses and somebody else registers it, an
automation platform account is closed, a contractor's test endpoint was never removed. Deliveries keep
succeeding — the receiver returns 200 — so **nothing in the product reports a problem**. This is found
by someone noticing, not by an alarm.

1. **Pause the endpoint**, do not delete it. `PATCH /webhooks/endpoints/{uid}` with
   `status: "paused"`. Pausing stops delivery and keeps the history, which is the evidence of what
   left. Deleting removes the subscription and the delivery log together.
2. **Establish what reached it.** `webhook_deliveries` holds one row per event with the exact
   `payload` that was sent and `webhook_attempts` holds each attempt and its response status. The
   payload is the closed slot set — a matter reference, a hearing date, a court — and never document
   text, notes or a client's address. Say that precisely: the difference between "a hearing date
   leaked" and "a case file leaked" is the whole severity assessment.
3. **Rotate that endpoint's secret** (`POST /webhooks/endpoints/{uid}/rotate`) before it is re-enabled,
   even though the holder could only ever verify with it and never sign *to* the workspace. There is no
   inbound surface, which bounds this incident: whoever held the address could read what was sent and
   could do nothing else.
4. **Then the firm**, because the events are their clients' business and the endpoint was their
   registration. The product cannot tell a stale address from a correct one, and this is the sentence
   to say plainly rather than imply it was a platform fault.

### 7b. `WEBHOOK_SIGNING_KEY` exposed

> ⚠️ **Rotating this key re-keys every tenant in the deployment at once, silently.** Every endpoint's
> secret is derived from it (`webhooks/secrets.py`), so a rotation makes every firm's verifier start
> rejecting every delivery, with no error the product can show them. Treat the rotation as an outage
> you schedule, not as a remediation you perform immediately.

What the key does and does not expose, stated before anything else, because it decides the urgency:

* It lets the holder **forge a delivery** to any endpoint whose uid they also know — the signature
  would verify, so a firm's automation would act on an event Madhav.ai never sent.
* It **does not** read anything. It is not a credential against this workspace, this database, or any
  tenant's data. Nothing inbound exists for it to authenticate to.

1. **Decide whether it actually left.** `Backend/.env` is not tracked;
   `scripts/check_secrets.py` scans tracked files only and **does not scan history**, so a key
   committed and later removed will not be found by it. Check the history explicitly.
2. **Tell every firm with an active endpoint before rotating, not after.** Their verifier will start
   refusing the moment the key changes, and from their side that is indistinguishable from an attack.
   `SELECT DISTINCT organization_id FROM webhook_endpoints WHERE status = 'active';`
3. **Pause deliveries while rotating**: `MAINTENANCE_INTERVAL_SECONDS=0` and restart stops the
   `webhook_delivery` step. Queued rows stay queued; nothing is lost.
4. **Rotate the key, then bump every endpoint's `secret_version`** so the old derivation is dead even
   for an endpoint nobody re-registers:
   `UPDATE webhook_endpoints SET secret_version = secret_version + 1;`
   Then each firm takes its new secret from `/settings/integrations`. There is no route that can show
   them the old one, which is the design working.
5. **Record it in `regulatory_watch.md` and ask counsel.** Whether a forgeable signature over hearing
   dates is a reportable personal-data breach is a question of law. The 72-hour clock under the DPDP
   Rules starts from becoming aware, not from concluding.
6. **Add the case to `webhooks_check.py`.**

**What would have caught 7a**: nothing in this product, today. An endpoint returning 200 is indistinguishable
from a correct one. The honest mitigation is that a firm re-confirms its endpoints periodically, and that
is not built — it is recorded here rather than claimed.
