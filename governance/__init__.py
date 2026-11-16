"""Who among the Madhav.ai staff may do what, and what a second person must agree to.

Two halves, deliberately separate:

* `approvals.py` — the second person. Generalized from `support/service.py`,
  which has carried a two-person rule in production.
* `roles.py` — the role templates and the capability grants behind them.

Neither decides whether a caller is staff at all: `authz/engine.py` does, and
`authz/guard.py::require_capability` is still the first thing every handler
calls. An approval is not an authorization — it is a second person agreeing to
an action the caller was already permitted to take.
"""
