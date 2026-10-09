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
