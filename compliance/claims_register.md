# Claims register

Every statement the product makes about itself is a claim somebody may have to stand behind. This lists
the ones the **application** makes, what makes each true, and how that is kept true. It also lists what
has to be decided before anything is said outside the application.

Risk register: sections 9, 47, R, AX, AY.

## Claims the application makes today

| Where | What it says | What makes it true | Kept true by |
|---|---|---|---|
| Research answers | "Verified" | Every marker, named case, reporter citation and quotation in the answer was found in the passages it was drawn from. It is a statement about what the answer cites, not that every sentence cites something: a sentence with no reference is not checked, and its card shows no source link. | `rag/citation_verifier.py`; `citation_verifier_check.py`; `contract-check.mjs` allows one green state only |
| Research answers | "Partly verified", "Unverified", "Insufficient evidence" | What the same check found, with the specific items it could not confirm listed under the answer. | as above |
| Judgment lists | "No adverse treatment found" | The corpus records no negative treatment of the judgment. It was "Good Law" and was changed: the corpus can say what it found, not what the law is. | `Frontend/lib/data.ts`; `contract-check.mjs` |
| Every export of a draft | "This draft requires review by a qualified advocate before filing." | It is a draft. | One sentence in `drafting/content.py`, used by PDF, DOCX, Markdown and text; `prompt_safety_check.py` |
| Deleting a matter | Hidden now, restorable until a date, then removed with everything derived from it. | That is what happens. | `retention/deletion.py`; `deletion_graph_check.py` |
| Deleting an account | Closed straight away and removed after a stated number of days; signing in before then restores it. Lists what is removed (the Personal workspace, with this account's own counts; profile, photo, password, sign-in history), what is not (a firm's work), and what is kept (payment records and the security log). | Each sentence is read from the server for that account, and the removal is what the server then does. | `account/deletion.py`; `account_deletion_check.py` plants a marker in every store and looks for it afterwards; `account-lifecycle-ui-check.mjs` reads the dialog |
| Registering | "We sent a 6-digit code to …" and that nothing else works until it is entered. | The account is held at the door until the code comes back. | `auth/email_verification.py`; `email_verification_check.py`; `auth-ui-check.mjs` |
| Changing the sign-in address | "You still sign in with … until you enter it here." | The address changes only when the code mailed to the new one is entered. | `email_verification_check.py`; `account-lifecycle-ui-check.mjs` |
| A read-only or frozen workspace | Nothing is deleted for a billing reason; reading and export keep working. | Entitlement and retention are separate lifecycles. | `entitlements_check.py`, `retention_check.py` |
| Billing | The plan's price and interval; that cancelling keeps access to the end of the paid period. | The price is the catalogue's. | `contract-check.mjs` fails if an amount is written in a component |
| Legal holds | A hold prevents removal and hides nothing. | Enforced in the engine and in deletion. | `legal_hold_check.py` |
| Support access | Limited, time-limited, logged, and never reads case content. | The engine refuses every content action to a support principal. | `support_access_check.py` |

## Claims that were not true, and what was done

| Where | What it said | What happened | Now |
|---|---|---|---|
| Closing an account | "This permanently removes your profile and preferences." | The account was marked deleted and signed out. The row and what the person created remained. | Fixed: the account is removed, and the dialog describes that removal. People who closed an account before the fix were told it was deleted and it was not; `scripts/erase_closed_accounts.py` finishes it for them. |
| The same dialog | "Sign-in isn't enabled yet, so confirming clears your local profile…" | Shown even where sign-in was enabled. | Removed. With sign-in off the dialog says deletion is unavailable and offers no button. |

## Words the application may not use

`Frontend/scratchpad/contract-check.mjs` fails if any of these appears in text a user can see:

> good law · guaranteed · 100% accurate · court-ready · ready to file · legally valid · error-free ·
> always accurate · never wrong · hallucination-free · court-approved · government-approved ·
> bar council approved · win your case · guaranteed bail · verified by a lawyer · replaces a lawyer ·
> bank-grade · military-grade · fully secure · unhackable · end-to-end encrypted · ISO 27001 · SOC 2 ·
> HIPAA · DPDP compliant · GDPR compliant · fully compliant

Each is a claim about the law, about the output, or about a security posture or certification that
nobody has established. Adding a word to the list is one line; removing one needs the evidence that
makes it true.

## Before anything is said outside the application

There is no marketing site, pricing page or sales material in these repositories, so none of it has been
checked by anything. Whoever writes it owns these questions. Owner: UNASSIGNED.

| If it says | It needs |
|---|---|
| A number about accuracy or time saved | The dataset, the metric and the method, written down. |
| A customer's name or logo, a testimonial, a case study | That customer's written permission. |
| A partnership, endorsement or approval | Evidence of it. A conversation is not a partnership, and a public-sector customer is not an approval. |
| A feature | That it exists today, not on a roadmap. |
| "Your data is deleted", "never shared", "no human access", a region, an uptime figure | To match `retention_matrix.md`, `processors.json` and how support access works. Today: backups are undocumented, support access exists, and where data is processed is not recorded. |
| A security certification | The certificate. |
| A screenshot | No real client's data in it. |
