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
| Job records: what a job was asked, what it produced, the frames it streamed (failed and dead-lettered jobs included) | 30 days after the job finished; the row and its counts are kept | `retention.job_records_days` | Emptied, not deleted |
| The search log: what was searched, by which workspace | 180 days | `retention.search_events_days` | Deleted |
| Sent email in the outbox (invitation links, one-time codes, notices) | 30 days after sending | `retention.outbound_messages_days` | Deleted. Unsent mail is kept until sent |
| Export files | Until the export's own expiry | `exports.ttl_hours` | File removed by the export sweep; the row is kept |
| A downloaded draft's temporary file | Seconds | — | Removed when the response has been sent |
| A shared link | Until its expiry, within a platform maximum | platform share settings | Stops opening; the row is kept |
| A one-time code | Minutes | — | Stops working; the row is kept |

## What is kept until someone deletes it

Matters and everything in them, documents and their extracted text, drafts and their earlier versions,
sessions and their messages, calendar entries, practice-level tasks and notes, annotations on judgments.

A legal hold stops any of it being deleted or purged, and is never lifted by the system.

## What has no period yet

A retention period has not been decided for any of these, and nothing removes them.

| Data | What accumulates | Who decides |
|---|---|---|
| The audit stream (`audit_events`, and the older `audit_logs`) | Every audited action, indefinitely | UNASSIGNED |
| Sessions (`auth_sessions`) | Expired and revoked rows: IP address and user agent | UNASSIGNED |
| External sharing records | Recipients' email addresses, expired links, used codes | UNASSIGNED |
| Invitations | Invited addresses after acceptance or expiry | UNASSIGNED |
| Notifications | Titles of items, until the item itself is purged | UNASSIGNED |
| Billing records | Subscriptions, payments, provider events | Finance and counsel — UNASSIGNED |
| Enterprise enquiries and contracts | Contact details and terms | UNASSIGNED |
| Support access records | Who was granted access to which workspace, and every read | UNASSIGNED |
| Research loader events | That a workspace opened a judgment's analysis | UNASSIGNED |
| Closed accounts | The account row, marked deleted (see below) | UNASSIGNED |

## What is not in these repositories

| Data | Why it matters |
|---|---|
| Database backups | A backup holds everything the database held when it was taken. Deleted data persists in one until the backup itself expires. Nothing here says how long that is. |
| Application logs | Redacted and free of case content by rule, but where they go and how long they stay is the deployment's. |
| Copies at an outside model provider | Only if a workspace authorized it and the platform enabled it. The provider's own retention applies. |

## Known mismatches between what is said and what is done

- **Closing an account.** The dialog describes deletion. The backend marks the account deleted and ends
  its sessions; the account row and everything the person created remain. Open by decision; recorded as
  DP-009 and POLICY-005 in the control register.
- **Anything a notice promises.** No privacy notice or terms have been published, so nothing has been
  promised yet. When they are written, each period they state must be one of the rows above.
