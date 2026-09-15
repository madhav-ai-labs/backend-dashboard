"""Job progress: a live in-process bus plus durable milestones.

**The job is durable; a connection is only a view of it.** Every event a job
emits goes to the in-process bus, where any number of views — the SSE of the
request that started it, a reattaching tab — receive it live. Milestones (stage,
degradation, done, error) are also written to `orch_job_events`; the text typed
so far is coalesced into `orch_jobs.partial_output` at most once a second.

So a view that disconnects loses nothing, and a view that arrives late — or in a
different process, or after a restart — rebuilds from Postgres and then follows
live: it subscribes first, replays what it missed, and skips duplicates by seq.
"""
from __future__ import annotations

import json
import queue
import threading
import time
from dataclasses import dataclass
from typing import Any, Iterator

from Backend.db import as_jsonb, execute, fetch_all, fetch_one, to_jsonable

#: Events worth keeping. Tokens are never stored individually.
DURABLE_EVENTS = frozenset({"stage", "degradation", "done", "error", "brief", "finding", "job", "workflow",
                            "meta", "section"})
TERMINAL_EVENTS = frozenset({"done", "error"})
TERMINAL_STATUSES = frozenset({"succeeded", "degraded", "validation_failed", "failed", "cancelled", "expired",
                               "dead_letter"})

PARTIAL_FLUSH_S = 1.0


def sse(event: str, data: dict[str, Any], seq: int | None = None) -> str:
    """One SSE frame. The `id:` line is what a reconnecting view resumes from."""
    body = json.dumps(to_jsonable(data), ensure_ascii=False, default=str)
    prefix = f"id: {seq}\n" if seq else ""
    return f"{prefix}event: {event}\ndata: {body}\n\n"


@dataclass
class Frame:
    event: str
    data: dict[str, Any]
    seq: int = 0


class _Channel:
    def __init__(self) -> None:
        self.subscribers: list[queue.Queue] = []
        self.partial = ""
        self.closed = False


class EventBus:
    """Fan-out keyed by job id and workflow id. Thread-safe."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._channels: dict[str, _Channel] = {}

    def _channel(self, key: str) -> _Channel:
        ch = self._channels.get(key)
        if ch is None:
            ch = self._channels[key] = _Channel()
        return ch

    def open(self, key: str) -> None:
        with self._lock:
            ch = self._channel(key)
            ch.closed = False
            ch.partial = ""  # a retry types its text afresh

    def subscribe(self, key: str) -> queue.Queue:
        q: queue.Queue = queue.Queue()
        with self._lock:
            ch = self._channel(key)
            if ch.closed:
                q.put(None)
            ch.subscribers.append(q)
        return q

    def subscribe_with_snapshot(self, key: str) -> tuple[queue.Queue, str | None]:
        """Subscribe and read the text so far in one step.

        Atomic under the bus lock, so every token is either already in the
        snapshot or arrives on the queue afterwards — never both, never neither.
        `None` snapshot means this process has no live channel for the job.
        """
        q: queue.Queue = queue.Queue()
        with self._lock:
            ch = self._channels.get(key)
            snapshot = ch.partial if ch else None
            ch = self._channel(key)
            if ch.closed:
                q.put(None)
            ch.subscribers.append(q)
        return q, snapshot

    def unsubscribe(self, key: str, q: queue.Queue) -> None:
        with self._lock:
            ch = self._channels.get(key)
            if ch and q in ch.subscribers:
                ch.subscribers.remove(q)

    def publish(self, key: str, frame: Frame) -> None:
        with self._lock:
            ch = self._channel(key)
            if frame.event == "token":
                ch.partial += frame.data.get("content", "")
            targets = list(ch.subscribers)
        for q in targets:
            q.put(frame)

    def partial(self, key: str) -> str:
        with self._lock:
            ch = self._channels.get(key)
            return ch.partial if ch else ""

    def is_live(self, key: str) -> bool:
        with self._lock:
            ch = self._channels.get(key)
            return bool(ch and not ch.closed)

    def close(self, key: str) -> None:
        with self._lock:
            ch = self._channels.get(key)
            if not ch:
                return
            ch.closed = True
            targets = list(ch.subscribers)
            ch.subscribers.clear()
        for q in targets:
            q.put(None)
        # Keep the closed channel briefly so a view arriving a moment late still
        # sees "closed" rather than subscribing to nothing forever.
        threading.Timer(60.0, self._forget, args=(key,)).start()

    def _forget(self, key: str) -> None:
        with self._lock:
            ch = self._channels.get(key)
            if ch and ch.closed and not ch.subscribers:
                self._channels.pop(key, None)


bus = EventBus()


def job_key(job_id: int) -> str:
    return f"job:{job_id}"


def workflow_key(workflow_id: int) -> str:
    return f"workflow:{workflow_id}"


# ---------------------------------------------------------------------------
# Durable side
# ---------------------------------------------------------------------------

class JobEmitter:
    """What a running job uses to report progress. One per execution."""

    def __init__(self, job_id: int, workflow_id: int, job_uid: str):
        self.job_id = job_id
        self.workflow_id = workflow_id
        self.job_uid = job_uid
        self._partial: list[str] = []
        self._last_flush = 0.0
        self._lock = threading.Lock()
        bus.open(job_key(job_id))

    def emit(self, event: str, data: dict[str, Any] | None = None) -> Frame:
        data = dict(data or {})
        if event == "stage":
            data.setdefault("job_id", self.job_uid)
        seq = 0
        if event in DURABLE_EVENTS:
            seq = append_event(self.job_id, self.workflow_id, event, data)
        frame = Frame(event, data, seq)
        bus.publish(job_key(self.job_id), frame)
        bus.publish(workflow_key(self.workflow_id), Frame(event, {**data, "job_id": self.job_uid}, seq))
        if event in TERMINAL_EVENTS:
            self.flush(force=True)
        return frame

    def token(self, text: str, **extra: Any) -> None:
        """A live token. `extra` rides on the frame (e.g. RAG's `section`)."""
        if not text:
            return
        with self._lock:
            self._partial.append(text)
        bus.publish(job_key(self.job_id), Frame("token", {**extra, "content": text}))
        self.flush()

    def flush(self, force: bool = False) -> None:
        now = time.monotonic()
        with self._lock:
            if not self._partial or (not force and now - self._last_flush < PARTIAL_FLUSH_S):
                return
            text = "".join(self._partial)
            self._last_flush = now
        execute("UPDATE orch_jobs SET partial_output = %s, updated_at = NOW() WHERE id = %s", [text, self.job_id])

    def close(self) -> None:
        self.flush(force=True)
        bus.close(job_key(self.job_id))


def append_event(job_id: int, workflow_id: int, event: str, data: dict[str, Any]) -> int:
    rows = execute(
        """
        INSERT INTO orch_job_events (job_id, workflow_id, seq, event, data)
        SELECT %s, %s, COALESCE(MAX(seq), 0) + 1, %s, %s FROM orch_job_events WHERE job_id = %s
        RETURNING seq
        """,
        [job_id, workflow_id, event, as_jsonb(to_jsonable(data)), job_id],
    )
    return int(rows[0]["seq"]) if rows else 0


def workflow_events_after(workflow_id: int, after_id: int = 0) -> list[tuple[int, str, Frame]]:
    rows = fetch_all(
        """
        SELECT e.id, j.job_uid::text AS job_uid, e.seq, e.event, e.data
        FROM orch_job_events e JOIN orch_jobs j ON j.id = e.job_id
        WHERE e.workflow_id = %s AND e.id > %s ORDER BY e.id
        """,
        [workflow_id, after_id],
    )
    return [(int(r["id"]), r["job_uid"], Frame(r["event"], {**(r["data"] or {}), "job_id": r["job_uid"]}, int(r["seq"])))
            for r in rows]


def view_workflow(workflow_id: int, *, poll_s: float = 1.0, heartbeat_s: float = 15.0) -> Iterator[str]:
    """SSE for a whole workflow: every job's milestones, then a final `workflow` frame.

    Follows Postgres (milestones only — no tokens), so it works the same for jobs
    running in any process. Ends when the workflow reaches a terminal status.
    """
    last_id = 0
    last_beat = time.monotonic()
    while True:
        for event_id, _job_uid, frame in workflow_events_after(workflow_id, last_id):
            last_id = event_id
            yield sse(frame.event, frame.data)
        row = fetch_one("SELECT workflow_uid::text AS workflow_id, status, progress, error_code, error_detail "
                        "FROM orch_workflows WHERE id = %s", [workflow_id]) or {}
        if row.get("status") in ("succeeded", "partially_failed", "failed", "cancelled") or not row:
            for event_id, _job_uid, frame in workflow_events_after(workflow_id, last_id):
                last_id = event_id
                yield sse(frame.event, frame.data)
            yield sse("workflow", row)
            return
        if time.monotonic() - last_beat > heartbeat_s:
            last_beat = time.monotonic()
            yield sse("workflow", row)
        time.sleep(poll_s)


def events_after(job_id: int, after_seq: int = 0) -> list[Frame]:
    rows = fetch_all(
        "SELECT seq, event, data FROM orch_job_events WHERE job_id = %s AND seq > %s ORDER BY seq",
        [job_id, after_seq],
    )
    return [Frame(r["event"], r["data"] or {}, int(r["seq"])) for r in rows]


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def view_job(job_id: int, *, after_seq: int = 0, subscription: queue.Queue | None = None,
             replay: bool = True, poll_s: float = 0.5, heartbeat_s: float = 15.0) -> Iterator[str]:
    """SSE frames for a job: replay what the viewer missed, then follow it live.

    Closing this generator (a client disconnecting) only unsubscribes. The job
    is untouched.
    """
    key = job_key(job_id)
    snapshot: str | None = None
    if subscription is not None:
        q = subscription
    else:
        q, snapshot = bus.subscribe_with_snapshot(key)
    last_seq = after_seq
    subscribed = True
    try:
        if replay:
            for frame in events_after(job_id, after_seq):
                last_seq = max(last_seq, frame.seq)
                yield sse(frame.event, frame.data, frame.seq)
                if frame.event in TERMINAL_EVENTS:
                    return
            # In-process, the snapshot was taken atomically with the subscription.
            # Otherwise the coalesced copy in Postgres is the best there is.
            partial = snapshot if snapshot is not None else (
                fetch_one("SELECT partial_output FROM orch_jobs WHERE id = %s", [job_id]) or {}
            ).get("partial_output")
            if partial:
                yield sse("partial", {"content": partial})

        last_beat = time.monotonic()
        while True:
            try:
                frame = q.get(timeout=poll_s)
            except queue.Empty:
                frame = False
            if frame is None:
                # Channel closed. Anything durable we have not yet shown is in Postgres.
                for missed in events_after(job_id, last_seq):
                    last_seq = max(last_seq, missed.seq)
                    yield sse(missed.event, missed.data, missed.seq)
                    if missed.event in TERMINAL_EVENTS:
                        return
                status = (fetch_one("SELECT status FROM orch_jobs WHERE id = %s", [job_id]) or {}).get("status")
                if status in TERMINAL_STATUSES or status is None:
                    return
                # Not finished — requeued, or retrying on a pool. Follow it from
                # Postgres (and live again if it restarts in this process).
                bus.unsubscribe(key, q)
                q = queue.Queue()
                subscribed = False
                continue
            if frame is False:
                # No live channel in this process (job running elsewhere, or after
                # a restart): follow Postgres instead.
                if subscribed and bus.is_live(key) is False:
                    subscribed = False
                if not subscribed and bus.is_live(key):
                    # The job started running in this process again: follow it live.
                    q = bus.subscribe(key)
                    subscribed = True
                    continue
                if not subscribed or not bus.is_live(key):
                    for missed in events_after(job_id, last_seq):
                        last_seq = max(last_seq, missed.seq)
                        yield sse(missed.event, missed.data, missed.seq)
                        if missed.event in TERMINAL_EVENTS:
                            return
                    status = (fetch_one("SELECT status FROM orch_jobs WHERE id = %s", [job_id]) or {}).get("status")
                    if status in TERMINAL_STATUSES:
                        for missed in events_after(job_id, last_seq):
                            yield sse(missed.event, missed.data, missed.seq)
                        return
                if time.monotonic() - last_beat > heartbeat_s:
                    last_beat = time.monotonic()
                    yield ": keep-alive\n\n"
                continue
            if frame.seq and frame.seq <= last_seq:
                continue
            last_seq = max(last_seq, frame.seq)
            yield sse(frame.event, frame.data, frame.seq or None)
            if frame.event in TERMINAL_EVENTS:
                return
    finally:
        bus.unsubscribe(key, q)
