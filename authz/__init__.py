"""Madhav.ai authorization — one model for every context, feature and path.

    registry.py    actions, features, classification, capabilities, default roles
    principal.py   who is asking, in which context; the per-request snapshot
    resources.py   the security facts of a resource, read from the database
    engine.py      authorize / capabilities / effective verbs / list scoping
    external.py    decisions for verified external share recipients
    guard.py       require / require_capability / scope — what features call
    contexts.py    Personal and organization contexts: create, list, switch
    audit.py       structured authorization events
    admin.py       organization administration (members, roles, teams, grants, walls,
                   policy, offboarding) and access review / explanation
    router.py      /contexts, /authz/capabilities
    admin_router.py /org/*, /invitations/*, /matters/{uid}/participants, POST /organizations

Features never evaluate permissions themselves. They resolve a resource and
call `guard.require(action, resource)`, or filter a list with
`guard.scope(resource_type, verb, alias)`.
"""
