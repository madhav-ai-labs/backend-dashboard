# Published notices

One file per document. The application shows a file, and lets a person accept it, only when its header
says `published: true` **and** it has a `version` and a body. Every file here ships unpublished and
empty: the text is counsel's to write.

## Before you publish: it prompts everybody at once

`requires_acceptance` is true by default and acceptance is recorded per version, so the moment a
version goes live it is pending for **every account that has not accepted that exact text** —
which, for a first publication, is all of them. `PolicyBanner` then shows on every screen until
each person accepts. That is the mechanism working; it is also a product-wide, user-visible event
caused by editing a file that looks like documentation.

Run **`scripts/policy_status.py`** first. It prints the number, says why an unpublished notice is
blocked, and reports whether `PRIVACY_CONTACT_EMAIL` is set — a notice telling people how to reach
you is no use while the API serves no contact.

The banner's wording follows from this: a notice nobody has seen before says *"Please read and
accept"*, and only a document this person accepted an earlier version of says *"This has been
updated"*. `policies/service.py::pending` decides it per person, because the pending list alone
cannot tell a first publication from a revision.

## To publish a document

1. Put the approved text under the header, as Markdown.
2. Set `version` to something that identifies this text for good. The date it takes effect works
   (`"2026-11-01"`). Never reuse a version for different words.
3. Set `effective_from` and `published: true`.
4. Commit the file. The commit is the record of what the words were.
5. Run `scratchpad/compliance_check.py`. It permits a **complete** notice — a version, an
   effective date and a real body — and refuses an incomplete one, so a half-published notice
   fails rather than ships. It also refuses draft text left behind `published: false`, which is
   the thing worth guarding against: legal words sitting in the repository waiting for somebody to
   flip a flag without reading them.

## To change a published document

Edit the text **and change `version`**. Acceptance is recorded per version, so a new version is pending
for every account until that person accepts it; the app shows a banner asking them to.

Changing the text without changing the version would leave people recorded as having accepted words
they were never shown. Do not do that, even for a typo.

## Header

| Field | Meaning |
|---|---|
| `key` | The document's stable id, used in URLs (`/legal/privacy`). Lowercase letters, digits, `_`. |
| `title` | What the person sees. |
| `version` | Identifies this exact text. Letters, digits, `.`, `_`, `-`. |
| `published` | `true` only when the text is approved. |
| `requires_acceptance` | `true` if a person must accept it to register, and again when it changes. |
| `effective_from` | Shown beside the title. |

## What is recorded

`policy_acceptances`: the account, the document key, the version, when, and the request reference.
No copy of the text and nothing the person typed.
