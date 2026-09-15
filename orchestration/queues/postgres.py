"""The Postgres queue backend — `orch_queue_items` claimed with SKIP LOCKED.

§7 calls this "often simpler and sufficient" for FAST work, and on a single
machine with no Redis it is sufficient for all three pools. Ordering is the
scheduler's whole decision in one index scan:

    gate priority  →  gate rank  →  organisation start tag  →  user start tag  →  job id

so priority decides first, fair share between organisations next, then between
users of the same organisation, and arrival order breaks ties.
"""
from __future__ import annotations

from Backend.db import db_cursor, execute, fetch_one
from Backend.orchestration.queues.base import QueueItem


class PostgresQueue:
    name = "postgres"

    def push(self, item: QueueItem, cur=None) -> None:
        sql = """
            INSERT INTO orch_queue_items (job_id, queue_class, organization_id, gate_priority, gate_rank,
                                          fair_tag, user_tag, reserved_org, available_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, NOW() + make_interval(secs => %s))
            ON CONFLICT (job_id) DO NOTHING
        """
        params = [item.job_id, item.queue_class, item.organization_id, item.gate_priority, item.gate_rank,
                  item.org_tag, item.user_tag, item.reserved_org, max(0.0, item.delay_s)]
        if cur is not None:
            cur.execute(sql, params)
        else:
            execute(sql, params)

    def pop(self, queue_class: str, *, max_gate_priority: int = 3,
            reserved_for: int | None = None) -> QueueItem | None:
        # A reserved worker prefers its organisation's work but never idles while
        # other work waits; a general worker never takes work reserved for
        # someone else.
        reserved_clause = "(q.reserved_org IS NULL OR q.reserved_org = %s)" if reserved_for is not None \
            else "q.reserved_org IS NULL"
        order_prefix = "(q.organization_id = %s) DESC, " if reserved_for is not None else ""
        params: list = [queue_class, max_gate_priority]
        if reserved_for is not None:
            params.append(reserved_for)
            params.append(reserved_for)
        with db_cursor(commit=True) as cur:
            cur.execute(
                f"""
                DELETE FROM orch_queue_items WHERE job_id = (
                    SELECT q.job_id FROM orch_queue_items q
                    WHERE q.queue_class = %s AND q.available_at <= NOW() AND q.gate_priority <= %s
                      AND {reserved_clause}
                    ORDER BY {order_prefix}q.gate_priority, q.gate_rank, q.fair_tag, q.user_tag, q.job_id
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                RETURNING job_id, queue_class, organization_id, gate_priority, gate_rank, fair_tag, user_tag, reserved_org
                """,
                params,
            )
            row = cur.fetchone()
        if not row:
            return None
        return QueueItem(row["job_id"], row["queue_class"], row["organization_id"], row["gate_priority"],
                         row["gate_rank"], float(row["fair_tag"]), float(row["user_tag"]), row["reserved_org"])

    def remove(self, job_id: int) -> None:
        execute("DELETE FROM orch_queue_items WHERE job_id = %s", [job_id])

    def contains(self, job_id: int) -> bool:
        return bool(fetch_one("SELECT 1 AS x FROM orch_queue_items WHERE job_id = %s", [job_id]))

    def depth(self, queue_class: str | None = None) -> int:
        if queue_class:
            row = fetch_one("SELECT count(*) AS n FROM orch_queue_items WHERE queue_class = %s", [queue_class])
        else:
            row = fetch_one("SELECT count(*) AS n FROM orch_queue_items")
        return int((row or {}).get("n") or 0)

    def clear(self) -> int:
        rows = execute("DELETE FROM orch_queue_items RETURNING job_id")
        return len(rows or [])

    def ping(self) -> bool:
        try:
            fetch_one("SELECT count(*) AS n FROM orch_queue_items WHERE FALSE")
            return True
        except Exception:
            return False
