"""The product and capability registry.

Deliberately not named `registry`. There are already two authoritative things
by that name — `authz/registry.py`, the permission vocabulary, and
`orchestration/registry.py`, the operation catalogue — and a third would make
every import a guess. This package answers a different question: what does the
product consist of, and which parts of it actually work on this deployment.

    catalog.py   the inventory, declared in code, each entry naming its evidence
    service.py   reconciling that inventory with the database and with reality
    flags.py     feature flags: whether a surface is offered, never who may use it
    router.py    the staff API, under the existing /platform prefix
"""
