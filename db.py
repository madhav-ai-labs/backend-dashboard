"""PostgreSQL connection layer.

Uses a small ThreadedConnectionPool so the local backend behaves like a real
production service without requiring paid infrastructure.
"""
from __future__ import annotations

import json
import logging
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


def _make_pool() -> pool.ThreadedConnectionPool:
    if _settings.database_url:
        return psycopg2.pool.ThreadedConnectionPool(
            _settings.db_minconn,
            _settings.db_maxconn,
            dsn=_settings.database_url,
            connect_timeout=_settings.db_connect_timeout,
        )
    return psycopg2.pool.ThreadedConnectionPool(
        _settings.db_minconn,
        _settings.db_maxconn,
        **_settings.db_kwargs(),
    )


def init_pool() -> None:
    global _pool
    if _pool is None:
        _pool = _make_pool()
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
    return _pool.getconn()


def release_connection(conn, *, close: bool = False) -> None:
    global _pool
    if _pool is None:
        try:
            conn.close()
        except Exception:
            pass
        return
    _pool.putconn(conn, close=close)


@contextmanager
def db_cursor(commit: bool = False):
    conn = get_connection()
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            yield cur
        if commit:
            conn.commit()
        else:
            conn.rollback()
    except Exception:
        conn.rollback()
        raise
    finally:
        release_connection(conn)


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
