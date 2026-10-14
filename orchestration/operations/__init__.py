"""Operation declarations — importing this package registers every operation.

One module per feature. Each executor is a thin adapter over the feature's
existing service code: the orchestration layer decides when, where, how often
and on whose behalf it runs; the feature still decides what it does.
"""
from Backend.orchestration.operations import (  # noqa: F401
    casespace,
    casespace_research,
    documents,
    drafting,
    healing,
    research,
    search,
    study,
    system,
)
