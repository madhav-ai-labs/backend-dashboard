"""§17 — scoped locks for concurrent operations on the same case or draft.

A coordination convenience, not a correctness guarantee: two refinements of the
same draft should not run their commits interleaved, but what actually prevents a
stale write is the compare-and-set on the artifact's version (`versions.py`),
which holds even if a lock is lost.

Postgres session advisory locks on a dedicated connection, so a lock outlives no
process and needs no infrastructure. `LockBackend` is the seam for Redis locks.
"""
from __future__ import annotations

import time
from contextlib import contextmanager
from typing import Iterator, Protocol

from Backend.db import get_connection, release_connection
from Backend.orchestration.contracts import OrchestrationError


class LockBackend(Protocol):
    def hold(self, key: str, *, timeout_s: float) -> Iterator[None]: ...


class PostgresLocks:
    name = "postgres"

    @contextmanager
    def hold(self, key: str, *, timeout_s: float) -> Iterator[None]:
        conn = get_connection()
        conn.autocommit = True
        got = False
        try:
            deadline = time.monotonic() + timeout_s
            with conn.cursor() as cur:
                while True:
                    cur.execute("SELECT pg_try_advisory_lock(hashtext(%s))", [key])
                    got = bool(cur.fetchone()[0])
                    if got or time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            if not got:
                raise OrchestrationError(
                    "admission_rejected", "Another change to this is still being applied. Please try again in a moment.",
                    retry_after_s=5.0, data={"lock": key.split(":", 1)[0]},
                )
            yield
        finally:
            if got:
                try:
                    with conn.cursor() as cur:
                        cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", [key])
                except Exception:
                    pass
            conn.autocommit = False
            release_connection(conn)


_locks: LockBackend = PostgresLocks()


def hold(key: str, *, timeout_s: float = 30.0):
    return _locks.hold(key, timeout_s=timeout_s)


def artifact_key(artifact_uid: str) -> str:
    return f"artifact:{artifact_uid}"


def case_key(case_uid: str) -> str:
    return f"case:{case_uid}"
