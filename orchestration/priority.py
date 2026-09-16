"""§14 — priority is computed by the platform, never supplied by the client.

A request starts at its operation's declared class. Two verifiable signals move
it:

* **Up to URGENT** when the matter it belongs to has a hearing, deadline or
  filing on its calendar within 48 hours, or the organisation's plan carries a
  contracted SLO. A client-sent "urgent" flag does not exist to be abused.
* **Down one class** when a user has submitted an abusive volume in the last ten
  minutes (§10): demoted, never rejected — they still get served, just not
  ahead of everyone else.

Then the class is mapped onto the one model scheduler (`llm/scheduler.py`):
URGENT and NORMAL share P0 (a person is waiting) with rank putting URGENT first;
BACKGROUND is P1; BULK P3; an operation may pin a level (on-demand healing, P2).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from Backend.config import get_settings
from Backend.orchestration import control_plane
from Backend.orchestration.contracts import GATE_MAPPING, PriorityClass, TenantContext, demote
from Backend.orchestration.registry import Operation

ABUSE_WINDOW_S = 600


@dataclass
class PriorityDecision:
    priority_class: PriorityClass
    gate_rank: int
    reasons: list[str] = field(default_factory=list)
    #: Set by server code that places work on the gate itself (`pin_gate`).
    gate_priority: int | None = None

    def pin_gate(self, gate_priority: int, gate_rank: int) -> None:
        """The platform's own scheduling decision — e.g. a Research loader tier."""
        self.gate_priority, self.gate_rank = int(gate_priority), int(gate_rank)
        if self.gate_priority == 0 and self.priority_class in (PriorityClass.BACKGROUND, PriorityClass.BULK):
            self.priority_class = PriorityClass.NORMAL
        self.reasons.append(f"scheduled by the platform at P{self.gate_priority} rank {self.gate_rank}")

    def gate_priority_for(self, op: Operation) -> int:
        if self.gate_priority is not None:
            return self.gate_priority
        if op.gate_priority_override is not None:
            return op.gate_priority_override
        return GATE_MAPPING[self.priority_class][0]

    def as_dict(self) -> dict[str, Any]:
        return {"priority_class": self.priority_class.value, "gate_rank": self.gate_rank, "reasons": self.reasons}


def compute(cur, tenant: TenantContext, op: Operation, payload: dict[str, Any]) -> PriorityDecision:
    klass = op.priority_class
    reasons = [f"{op.name} is {klass.value} work"]

    if klass is PriorityClass.NORMAL:
        if tenant.plan_type in control_plane.urgent_plans():
            klass = PriorityClass.URGENT
            reasons.append(f"the {tenant.plan_type} plan carries a contracted SLO")
        else:
            deadline = control_plane.upcoming_deadline(tenant.organization_id, tenant.matter_id)
            if deadline:
                klass = PriorityClass.URGENT
                reasons.append(f"{deadline['event_type']} '{deadline['title']}' is within 48 hours")

    threshold = int(get_settings().orchestration_abuse_threshold)
    if tenant.user_id is not None and not tenant.system:
        cur.execute(
            "SELECT count(*) AS n FROM orch_requests WHERE organization_id = %s AND user_id = %s "
            "AND created_at > NOW() - make_interval(secs => %s)",
            [tenant.organization_id, tenant.user_id, ABUSE_WINDOW_S],
        )
        recent = int(cur.fetchone()["n"])
        if recent >= threshold and klass not in (PriorityClass.BULK,):
            demoted = demote(klass)
            reasons.append(f"{recent} requests in {ABUSE_WINDOW_S // 60} minutes: demoted from {klass.value} to {demoted.value}")
            klass = demoted

    rank = GATE_MAPPING[klass][1]
    return PriorityDecision(klass, rank, reasons)
