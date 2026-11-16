"""One page: is the service all right, and if not, what is wrong.

    overview.now()

Everything here is read from somewhere that already knows the answer — the
dependency probes, `orch_jobs`, the breakers, the incidents and the cases. It
computes no new measure and stores nothing, so there is no second figure to
disagree with the first.

## It says when it does not know

A dependency nobody has measured is reported as `not measured`, not as healthy.
`orchestration/health.py::state` answers `available` for a probe it has never
heard of, which is the right default for a request that must not be blocked by
a missing probe and exactly the wrong one on a status page — the same
distinction `product/service.py` draws about evidence. A reader is told which
of the three it is.

## There is no composite health score

A single green light over nine probes, two queues and an incident list is a
number that hides the thing it is summarising. What this returns is a short
list of what is **not** right, and nothing when that list is empty.
"""
from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one, table_exists
from Backend.operations import cases, incidents, jobs


def dependencies() -> list[dict[str, Any]]:
    """Every dependency's last measured state, durable record first.

    `dependency_health` survives a restart and is written by whichever process
    last probed; the in-process registry is fresher. A probe with no record
    anywhere is reported as unmeasured rather than defaulted to healthy.
    """
    rows: dict[str, dict[str, Any]] = {}
    if table_exists("dependency_health"):
        for row in fetch_all(
                "SELECT dependency, state, breaker_state, detail, checked_at, changed_at "
                "FROM dependency_health ORDER BY dependency"):
            rows[str(row["dependency"])] = {**dict(row), "source": "recorded"}
    try:
        from Backend.orchestration.health import get_health

        for live in get_health().snapshot():
            name = str(live["dependency"])
            rows[name] = {**rows.get(name, {}), "dependency": name, "state": live["state"],
                          "breaker_state": live.get("breaker"), "detail": live.get("detail"),
                          "source": "live"}
    except Exception:  # noqa: BLE001 - a status page must not fail on the registry
        pass
    if not rows:
        return []
    return sorted(rows.values(), key=lambda r: str(r["dependency"]))


def now(*, window_minutes: int = 60) -> dict[str, Any]:
    """What a staff engineer should look at first."""
    probes = dependencies()
    failing_jobs = jobs.failing(window_minutes=window_minutes)
    queue = jobs.queues()
    open_incidents = incidents.listing(open_only=True, limit=20)
    open_cases = cases.listing(open_only=True, limit=20)
    dead = fetch_one("SELECT count(*) AS n FROM orch_jobs WHERE status = 'dead_letter'")

    attention: list[dict[str, Any]] = []
    for probe in probes:
        if probe.get("state") == "unavailable":
            attention.append({"kind": "dependency", "detail": f"{probe['dependency']} is down.",
                              "severity": "high"})
        elif probe.get("state") == "degraded":
            attention.append({"kind": "dependency",
                              "detail": f"{probe['dependency']} is degraded.",
                              "severity": "normal"})
        if (probe.get("breaker_state") or "closed") == "open":
            attention.append({"kind": "breaker",
                              "detail": f"The breaker on {probe['dependency']} is open.",
                              "severity": "high"})
    expired = int(queue["leases_expired"] or 0)
    if expired > 0:
        attention.append({
            "kind": "lease",
            "detail": f"{expired} job{'s hold' if expired != 1 else ' holds'} an expired lease. "
                      "Either a worker died or the reclaim is not running.",
            "severity": "high"})
    dead_count = int((dead or {}).get("n") or 0)
    if dead_count > 0:
        attention.append({
            "kind": "dead_letter",
            "detail": f"{dead_count} job{'s have' if dead_count != 1 else ' has'} given up.",
            "severity": "normal"})
    for one in open_incidents:
        if one["severity"] in incidents.LOUD:
            attention.append({"kind": "incident",
                              "detail": f"{one['reference']} ({one['severity']}) is {one['status']}.",
                              "severity": "high"})
    urgent = [c for c in open_cases if c["priority"] == "urgent"]
    if urgent:
        attention.append({"kind": "cases",
                          "detail": f"{len(urgent)} urgent support cases are open.",
                          "severity": "normal"})

    return {
        "dependencies": probes,
        "dependencies_measured": bool(probes),
        "queues": queue,
        "jobs": failing_jobs,
        "dead_letters": dead_count,
        "incidents": {"configured": incidents.available(), "open": open_incidents},
        "cases": {"configured": cases.available(), "open": open_cases},
        # The whole point of the page. Empty means nothing is wrong that this
        # can see — which is not the same as "everything is fine", and the
        # `dependencies_measured` flag above is how a reader tells.
        "needs_attention": attention,
    }
