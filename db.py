"""PostgreSQL connection layer.

Uses a small ThreadedConnectionPool so the local backend behaves like a real
production service without requiring paid infrastructure.
"""
from __future__ import annotations

import contextvars
import logging
import threading
from contextlib import contextmanager
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterable, Sequence
from uuid import UUID

import psycopg2
from psycopg2 import pool
from psycopg2.extras import RealDictCursor, Json

from Backend.config import get_settings

log = logging.getLogger(__name__)
_settings = get_settings()
_pool: pool.ThreadedConnectionPool | None = None
# psycopg2's pool raises the instant it is empty. With orchestration's worker
# pools, relay and watchdog sharing it, a momentary burst must WAIT for a
# connection rather than fail a job, so every checkout goes through this
# semaphore first. Admission (orchestration/admission.py) still refuses new
# heavy work before the pool is saturated; this only smooths what is already in.
_slots: threading.BoundedSemaphore | None = None
POOL_WAIT_SECONDS = 15.0


# Session settings applied by the server at connect time, so they cost no extra
# round trip and cannot be forgotten by a caller.
#
# `hnsw.iterative_scan` is not optional once the ANN index exists. An HNSW scan
# walks the index globally and applies the WHERE clause afterwards, so a
# selective filter -- `case_uid = ...`, roughly 0.3% of 560k chunks -- discards
# every one of the ef_search candidates and the query returns ZERO rows. No
# error, no warning: Research Mode would simply stop finding semantic evidence.
# Measured on this database: `off` returns 0 rows, `strict_order` returns 5.
#
# Safe on a server without pgvector: PostgreSQL accepts any namespaced GUC at
# connect time as a placeholder, whether or not an extension defines it.
SESSION_OPTIONS = "-c hnsw.iterative_scan=strict_order"


def _make_pool() -> pool.ThreadedConnectionPool:
    if _settings.database_url:
        return psycopg2.pool.ThreadedConnectionPool(
            _settings.db_minconn,
            _settings.db_maxconn,
            dsn=_settings.database_url,
            connect_timeout=_settings.db_connect_timeout,
            options=SESSION_OPTIONS,
        )
    return psycopg2.pool.ThreadedConnectionPool(
        _settings.db_minconn,
        _settings.db_maxconn,
        options=SESSION_OPTIONS,
        **_settings.db_kwargs(),
    )


def init_pool() -> None:
    global _pool, _slots
    if _pool is None:
        _pool = _make_pool()
        _slots = threading.BoundedSemaphore(_settings.db_maxconn)
        log.info("PostgreSQL pool initialized")


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.closeall()
        _pool = None
        log.info("PostgreSQL pool closed")


def get_connection():
    global _pool
    if _pool is None:
        init_pool()
    assert _pool is not None
    slots = _slots
    if slots is not None and not slots.acquire(timeout=POOL_WAIT_SECONDS):
        raise pool.PoolError(f"connection pool exhausted (waited {POOL_WAIT_SECONDS:.0f}s)")
    try:
        return _pool.getconn()
    except Exception:
        if slots is not None:
            slots.release()
        raise


def release_connection(conn, *, close: bool = False) -> None:
    global _pool
    if _pool is None:
        try:
            conn.close()
        except Exception:
            pass
        return
    try:
        _pool.putconn(conn, close=close)
    finally:
        if _slots is not None:
            try:
                _slots.release()
            except ValueError:  # released more than acquired: a connection from before a pool reset
                pass


def pool_stats() -> dict[str, int]:
    """Connections in use and the ceiling -- what admission reads before accepting
    heavy work, so it refuses new work before the pool is exhausted rather than after."""
    if _pool is None:
        return {"in_use": 0, "max": int(_settings.db_maxconn), "idle": 0}
    in_use = len(getattr(_pool, "_used", {}) or {})
    idle = len(getattr(_pool, "_pool", []) or [])
    return {"in_use": in_use, "max": int(getattr(_pool, "maxconn", _settings.db_maxconn)), "idle": idle}


# A per-execution statement timeout. Orchestration sets it around HEAVY work (a
# corpus-wide search) so one runaway query ends as a classified `timeout` instead
# of holding a pooled connection for minutes. Unset -- the default -- changes nothing.
_statement_timeout_ms: contextvars.ContextVar[int | None] = contextvars.ContextVar("db_statement_timeout_ms", default=None)


@contextmanager
def statement_timeout(ms: int | None):
    token = _statement_timeout_ms.set(int(ms) if ms else None)
    try:
        yield
    finally:
        _statement_timeout_ms.reset(token)


# Work to do once the current transaction has actually committed — dropping a
# cache entry, say. Registering it inside the transaction and running it after
# the commit is what stops a rolled-back change from clearing a cache it never
# made, and stops a committed one from being missed.
_after_commit: contextvars.ContextVar[list | None] = contextvars.ContextVar("db_after_commit", default=None)


def after_commit(fn) -> None:
    """Run `fn` when the innermost committing `db_cursor` commits.

    Outside such a block (a read, or no transaction at all) it runs at once:
    the caller asked for work to happen after its change landed, and there is
    no change pending.
    """
    hooks = _after_commit.get()
    if hooks is None:
        fn()
        return
    hooks.append(fn)


@contextmanager
def db_cursor(commit: bool = False):
    conn = get_connection()
    hooks: list = []
    token = _after_commit.set(hooks) if commit else None
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            limit = _statement_timeout_ms.get()
            if limit:
                # LOCAL: ends with this transaction, so the pooled connection
                # goes back without it.
                cur.execute("SET LOCAL statement_timeout = %s", [limit])
            yield cur
        if commit:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        if token is not None:
            _after_commit.reset(token)
        release_connection(conn)
    for hook in hooks:
        try:
            hook()
        except Exception:                 # pragma: no cover - a cache sweep must never fail a request
            log.debug("after-commit hook failed", exc_info=True)


def fetch_all(sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
    with db_cursor() as cur:
        cur.execute(sql, params or [])
        return [dict(r) for r in cur.fetchall()]


def fetch_one(sql: str, params: Sequence[Any] | None = None) -> dict[str, Any] | None:
    with db_cursor() as cur:
        cur.execute(sql, params or [])
        row = cur.fetchone()
        return dict(row) if row else None


def execute(sql: str, params: Sequence[Any] | None = None, *, returning: bool = False) -> list[dict[str, Any]] | None:
    """Execute a write statement.

    If returning=True, or if the statement contains a RETURNING clause, rows are
    fetched and returned. This avoids the common footgun where callers forget to
    pass returning=True and silently lose generated IDs.
    """
    normalized = " ".join((sql or "").split()).upper()
    should_fetch = returning or " RETURNING " in f" {normalized} "
    with db_cursor(commit=True) as cur:
        cur.execute(sql, params or [])
        if should_fetch:
            return [dict(r) for r in cur.fetchall()]
        return None


def table_exists(table_name: str) -> bool:
    row = fetch_one(
        """
        SELECT EXISTS (
          SELECT 1 FROM information_schema.tables
          WHERE table_schema = 'public' AND table_name = %s
        ) AS exists
        """,
        [table_name],
    )
    return bool(row and row.get("exists"))


def column_exists(table_name: str, column_name: str) -> bool:
    """Whether one column is present, for a feature detected by more than a table.

    A schema file that grows a column after it was first applied cannot be
    detected by `table_exists`: the table is there, the column is not, and the
    feature fails at the first INSERT rather than at the check. Ask for the
    column when the feature needs one.
    """
    row = fetch_one(
        """
        SELECT EXISTS (
          SELECT 1 FROM information_schema.columns
          WHERE table_schema = 'public' AND table_name = %s AND column_name = %s
        ) AS exists
        """,
        [table_name, column_name],
    )
    return bool(row and row.get("exists"))


def view_exists(view_name: str) -> bool:
    row = fetch_one(
        """
        SELECT EXISTS (
          SELECT 1 FROM information_schema.views
          WHERE table_schema = 'public' AND table_name = %s
        ) AS exists
        """,
        [view_name],
    )
    return bool(row and row.get("exists"))


def to_jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, list):
        return [to_jsonable(v) for v in value]
    if isinstance(value, tuple):
        return [to_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: to_jsonable(v) for k, v in value.items()}
    return value


def rows_to_jsonable(rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    return [to_jsonable(dict(r)) for r in rows]


def as_jsonb(value: Any) -> Json:
    return Json(value)
