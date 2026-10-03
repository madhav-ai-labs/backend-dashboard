"""Provisioning: one service, three front doors.

    platform console ─┐
    admin API         ├─► authorization ─► provisioning.service ─► contexts/admin/
    CLI scripts       ─┘                                           entitlements/seats
                                                                        │
                                                                   audit + events

The console, the API and `Backend/scripts/provision.py` all call
`service.start_run()`. None of them touches provisioning state directly, and
`provisioning/steps.py` contains no SQL against `organizations`,
`organization_members`, `authz_*` or `org_policies` — it calls the same
functions the product does, so a customer provisioned by a script is
indistinguishable from one provisioned through the UI.
`scratchpad/migration_check.py` fails the suite if that stops being true.
"""
