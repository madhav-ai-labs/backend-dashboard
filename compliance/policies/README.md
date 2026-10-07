# Published notices

One file per document. The application shows a file, and lets a person accept it, only when its header
says `published: true` **and** it has a `version` and a body. Every file here ships unpublished and
empty: the text is counsel's to write.

## To publish a document

1. Put the approved text under the header, as Markdown.
2. Set `version` to something that identifies this text for good. The date it takes effect works
   (`"2026-11-01"`). Never reuse a version for different words.
3. Set `effective_from` and `published: true`.
4. Commit the file. The commit is the record of what the words were.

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
