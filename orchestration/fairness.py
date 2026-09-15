"""§10 — one fair-share state, used by the queue and by the model gate.

Start-time fair queueing (SFQ), hierarchical: first between organisations, then
between the users of an organisation. Each tenant carries a finish tag; a new
piece of work starts at `max(virtual_time, tenant's last finish)` and advances
the tenant's finish tag by `cost / weight`. Serving work in start-tag order means
a tenant who has just had a lot of capacity queues behind one who has had none —
however many requests the first one fires.

Two resources are scheduled with it, each with its own virtual clock:

  queue:<class>  which queued job a worker pool takes next
  gate           which waiting model call gets the model next (within a
                 priority level — the P0–P3 levels still decide first)

That is still one scheduler with one notion of fairness, not two competing ones:
the same weights, the same tenants, the same persisted state.

Weights come from the plan tier (`control_plane.plan_weight`), so an enterprise
plan gets a larger share without ever being able to take all of it.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass

from Backend.db import execute, fetch_all


@dataclass(frozen=True)
class Tags:
    org_tag: float
    user_tag: float


class FairShare:
    def __init__(self, *, persist: bool = True):
        self._lock = threading.Lock()
        self._virtual: dict[str, float] = {}      # clock name -> virtual time
        self._finish: dict[str, float] = {}       # "<clock>|<tenant>" -> last finish tag
        self._weights: dict[str, float] = {}
        self._persist = persist
        self._loaded = not persist

    # -- persistence -------------------------------------------------------

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            for row in fetch_all("SELECT tenant_key, weight, last_finish_tag FROM fair_share"):
                self._finish[row["tenant_key"]] = float(row["last_finish_tag"])
                self._weights[row["tenant_key"].split("|", 1)[-1]] = float(row["weight"])
            for key, tag in self._finish.items():
                clock = key.split("|", 1)[0]
                self._virtual[clock] = min(self._virtual.get(clock, tag), tag)
        except Exception:
            # Fairness degrades to arrival order without its history; it must
            # never be the reason a request fails.
            pass

    def _save(self, key: str, weight: float, tag: float) -> None:
        if not self._persist:
            return
        try:
            execute(
                """
                INSERT INTO fair_share (tenant_key, weight, last_finish_tag) VALUES (%s, %s, %s)
                ON CONFLICT (tenant_key) DO UPDATE SET weight = EXCLUDED.weight,
                    last_finish_tag = EXCLUDED.last_finish_tag, updated_at = NOW()
                """,
                [key, weight, tag],
            )
        except Exception:
            pass

    # -- scheduling --------------------------------------------------------

    def _start(self, clock: str, tenant: str, cost: float, weight: float) -> tuple[float, float, str]:
        v = self._virtual.get(clock, 0.0)
        key = f"{clock}|{tenant}"
        start = max(v, self._finish.get(key, 0.0))
        finish = start + max(cost, 1e-6) / max(weight, 1e-6)
        self._finish[key] = finish
        self._weights[tenant] = weight
        return start, finish, key

    def tag(self, clock: str, *, organization_id: int, user_key: str, cost: float, weight: float = 1.0) -> Tags:
        """Start tags for one piece of work on `clock`."""
        with self._lock:
            self._load()
            org_start, org_finish, org_key = self._start(clock, f"org:{organization_id}", cost, weight)
            user_clock = f"{clock}/org:{organization_id}"
            user_start, user_finish, user_key_full = self._start(user_clock, user_key, cost, 1.0)
        self._save(org_key, weight, org_finish)
        self._save(user_key_full, 1.0, user_finish)
        return Tags(org_start, user_start)

    def served(self, clock: str, tags: Tags, *, organization_id: int) -> None:
        """The scheduler started work with these tags: advance the virtual clocks."""
        with self._lock:
            self._virtual[clock] = max(self._virtual.get(clock, 0.0), tags.org_tag)
            user_clock = f"{clock}/org:{organization_id}"
            self._virtual[user_clock] = max(self._virtual.get(user_clock, 0.0), tags.user_tag)

    def virtual_time(self, clock: str) -> float:
        with self._lock:
            self._load()
            return self._virtual.get(clock, 0.0)

    def reset(self) -> None:
        with self._lock:
            self._virtual.clear()
            self._finish.clear()
            self._weights.clear()


_fair = FairShare()


def get_fair_share() -> FairShare:
    return _fair


def set_fair_share(fair: FairShare) -> None:
    global _fair
    _fair = fair
