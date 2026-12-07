# Retention matrix

How long each kind of data is kept **today**, by what mechanism, and where to change it. This is a
description of what the system does, not a policy: the risk register says the periods must be set after
legal and contractual review, and that review has not happened. `data_map.json` has the same facts per
table.

Every window below is a platform setting (table `platform_settings`), read on each housekeeping pass, so
changing one needs no release. `0` switches that step off. Housekeeping runs every
`MAINTENANCE_INTERVAL_SECONDS` (15 minutes) from `orchestration/maintenance.py`.

## What has a period

| Data | Kept for | Setting | Mechanism |
|---|---|---|---|
| A deleted matter, document, draft, session or calendar entry | Hidden at once; removed after 30 days | `retention.grace_days.default`, or `retention.grace_days.org.<id>` for one workspace | `retention/deletion.py`: a tracked request, a recorded step per store, a tombstone kept |
| A deleted account | Closed at once; removed after 30 days, with the Personal workspace, profile, photo, sign-in details and the records naming the person. Signing in before then restores it | The same grace-period settings, read for the Personal workspace | `account/deletion.py`: a tracked request, a recorded step per store. The account row is kept, emptied |
| An account that never confirmed its address | 7 days | `auth.unverified_account_days` | Removed the same way, with no further waiting. Registering the address again removes it sooner |
| A confirmation code | 15 minutes, or five wrong guesses | — | The stored hash is removed; a new code replaces the old |
| A count of failed sign-ins against an address with no account (`login_throttle`) | 1 day after the last attempt | — | Pruned by housekeeping. Holds a keyed hash of the address, never the address |
| Job records: what a job was asked, what it produced, the frames it streamed (failed and dead-lettered jobs included) | 30 days after the job finished; the row and its counts are kept | `retention.job_records_days` | Emptied, not deleted |
| The search log: what was searched, by which workspace | 180 days | `retention.search_events_days` | Deleted |
| Sent email in the outbox (invitation links, one-time codes, notices, client updates) | 30 days after sending | `retention.outbound_messages_days` | Deleted. Unsent mail is kept until sent |
| A client's consent to be contacted (`client_consents`) | As long as the client record exists | — | Kept, never updated: withdrawing writes a new row. A deleted consent record could not answer why a message was sent, so it goes only when the matter is purged |
| What a client was told, and the attempts to tell them (`notification_events`, `notification_deliveries`, `delivery_attempts`, `notification_schedules`) | With the matter | — | Removed when the matter is purged. `delivery_attempts` holds result and error codes only — no recipient, no address, no body |
| Where a firm's automation listens, and what was sent to it (`webhook_endpoints`, `webhook_deliveries`, `webhook_attempts`) | With the workspace | — | Removed when the organization is deleted. **No secret is held to remove**: a signing secret is derived from the deployment key and the endpoint's uid, never stored. `webhook_deliveries.payload` is the same closed slot set the client's own message carries — no document text, no notes, no address |
| Export files | Until the export's own expiry | `exports.ttl_hours` | File removed by the export sweep; the row is kept |
| A downloaded draft's temporary file | Seconds | — | Removed when the response has been sent |
| A shared link | Until its expiry, within a platform maximum | platform share settings | Stops opening; the row is kept |
| A one-time code | Minutes | — | Stops working; the row is kept |

## What is kept until someone deletes it

Matters and everything in them, documents and their extracted text, drafts and their earlier versions,
sessions and their messages, calendar entries, practice-level tasks and notes, annotations on judgments.
What is recorded about a matter (`matter_facts`, the settled conflicts, the review queue) is kept with
the matter and goes when it is purged; a corrected value is kept as history, not erased.

A matter's client contact (`matter_clients`) is kept the same way. So is the record of what that client
was told: those rows are the answer to "when was my client informed?", and a product that could not
answer it would be worse than one that keeps the record.

A legal hold stops any of it being deleted or purged, and is never lifted by the system.

## What has no period yet

A retention period has not been decided for any of these, and nothing removes them.

| Data | What accumulates | Who decides |
|---|---|---|
| The audit stream (`audit_events`, and the older `audit_logs`) | Every audited action, indefinitely | UNASSIGNED |
| Sessions (`auth_sessions`) | Expired and revoked rows of a live account: IP address and user agent. (Removed when the account is erased.) | UNASSIGNED |
| External sharing records | Recipients' email addresses, expired links, used codes | UNASSIGNED |
| Invitations | Invited addresses after acceptance or expiry | UNASSIGNED |
| Notifications | Titles of items, until the item itself is purged | UNASSIGNED |
| Billing records | Subscriptions, payments, provider events | Finance and counsel — UNASSIGNED |
| Enterprise enquiries and contracts | Contact details and terms | UNASSIGNED |
| Support access records | Who was granted access to which workspace, and every read | UNASSIGNED |
| Research loader events | That a workspace opened a judgment's analysis. (A person's are removed when their account is erased.) | UNASSIGNED |
| What is kept of an erased account | The emptied account row, the record of which notices it accepted, its payment records, and the audit stream | UNASSIGNED |

## What is not in these repositories

| Data | Why it matters |
|---|---|
| Database backups | A backup holds everything the database held when it was taken. Deleted data persists in one until the backup itself expires. Nothing here says how long that is. |
| Application logs | Redacted and free of case content by rule, but where they go and how long they stay is the deployment's. |
| Copies at an outside model provider | Only if a workspace authorized it and the platform enabled it. The provider's own retention applies. |

## Known mismatches between what is said and what is done

- **Accounts closed before closing meant deleting.** Closing an account used to mark it deleted and keep
  everything. It now removes it (`account/deletion.py`), and the dialog says exactly what. Accounts closed
  under the old behaviour are still in that state: `scripts/erase_closed_accounts.py` lists them (a dry
  run) and, with `--apply`, finishes the job.
- **Anything a notice promises.** No privacy notice or terms have been published, so nothing has been
  promised yet. When they are written, each period they state must be one of the rows above.
