"""The configured queue backend. `QUEUE_BACKEND=postgres` is the only one built.

A Redis backend implements `queues.base.QueueBackend` and is selected here; no
other module names a backend.
"""
from __future__ import annotations

from Backend.config import get_settings
from Backend.orchestration.queues.base import QueueBackend, QueueItem
from Backend.orchestration.queues.postgres import PostgresQueue

_backend: QueueBackend | None = None


def get_queue() -> QueueBackend:
    global _backend
    if _backend is None:
        name = (getattr(get_settings(), "queue_backend", "postgres") or "postgres").lower()
        if name != "postgres":
            raise RuntimeError(
                f"QUEUE_BACKEND={name!r} is not implemented. Postgres is the built backend; a Redis "
                "backend must implement orchestration.queues.base.QueueBackend and pass the backend-contract checks."
            )
        _backend = PostgresQueue()
    return _backend


def set_queue(backend: QueueBackend | None) -> None:
    global _backend
    _backend = backend


__all__ = ["QueueBackend", "QueueItem", "get_queue", "set_queue"]
