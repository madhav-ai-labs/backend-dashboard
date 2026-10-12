"""CaseSpace: what Madhav knows about one matter, and the one door to it.

A matter's content — its documents, their text, the facts recorded from them —
reaches a model, an index or a search only through this package:

    scope.py     opens a MatterScope: one matter, one person, one named task,
                 authorized by the engine. Every read is filtered by it. The
                 only module here that names a matter's tables.
    tasks.py     what each task may be given. Nothing more is assembled.
    context.py   builds the ContextPack a prompt is made from, records that it
                 did, and marks the job so the model adapter knows what it is
                 carrying.
    policy.py    where a matter's content may be processed, and who may say.

The research, RAG, search and study packages are never handed a scope and never
read a matter's tables. Research inside a matter lives in `casespace/research/`
and calls them as a library, with plain arguments.
"""
