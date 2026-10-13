"""Research inside one matter.

Everything here is served under `/casespace/{matter_uid}/research/…` and is
bound to that matter: its questions, its searches, what was saved and set
aside, and how each research position was reached.

**The existing Research Mode is not part of this package and is not changed by
it.** Nothing in `Backend/research`, `rag`, `search`, `boolean`, `retrieval`,
`study` or `precedent` imports from here, and none of their routes, prompts,
rankings or stored analyses is altered. This package *calls* them, as a
library, with plain arguments (a query, a judgment's id), and adds its own
layer on top: the matter's framing, a visible plan, coverage, saved research,
derived treatment, comparison with the matter.

Three things are true of every response this package gives:

* **It says what was searched and what was not** (`coverage.py`). The corpus
  here is Supreme Court judgments. High Court decisions, statute text,
  amendment history and the web are named as not searched, with the reason,
  every time.
* **It keeps the court's words apart from Madhav's.** A passage is quoted with
  its paragraph number. Anything Madhav wrote about it is labelled as that,
  with what a check of it found.
* **It concludes nothing for the lawyer.** A research position is provisional
  until a lawyer adopts it, and then it is theirs.

What leaves the matter: a question typed by a lawyer is searched in this
deployment's own database. No document text, no party name and no client
detail is put into a search or a prompt by this package except through a
context pack (`casespace/context.py`), which is what decides and records where
it may be processed.
"""
