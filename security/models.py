"""Request bodies that accept only the fields they declare.

Pydantic's default is to drop a field it does not know. That is convenient and,
on the routes that change who can do what, it is the wrong default: a body that
carries `role`, `organization_id`, `is_admin` or `amount_paise` alongside the
fields a route expects is either a client bug or somebody testing whether one
of them is honoured. Dropping it in silence hides the first and gives the
second no answer. Refusing it (422, naming the field) does neither.

`StrictModel` is the base for request bodies on the authentication, account,
administration, billing, provisioning, support, retention, export and sharing
routes — the ones where a field quietly taking effect would matter.
The content routes (search, drafting, documents) keep the lenient default:
their bodies are large, evolve with the UI, and carry nothing that grants
anything.

A field that holds free-form data (`preferences`, `metadata`) is still free
inside: the rule is about the body's own shape.
"""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")
