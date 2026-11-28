"""Durable capture queue: a message is on disk before anything can fail.

The Telegram handler only enqueues the raw update (and reacts 👀); a single
worker drains the queue in FIFO order, retrying failures with backoff. Jobs
interrupted by a crash or deploy are re-queued at startup, and
``(chat_id, message_id)`` is unique so Telegram redeliveries are ignored.

Stdlib ``sqlite3`` (one connection guarded by a lock) on the ``agent-data``
volume, next to the conversation checkpointer — no new dependency or service.
Methods are synchronous and tiny; async callers use ``asyncio.to_thread``.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable

import structlog

logger = structlog.get_logger()

# Delay before each retry; a job gets len(RETRY_DELAYS) + 1 attempts in total.
RETRY_DELAYS = (10, 60, 300)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS captures (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    last_error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS captures_due ON captures (status, next_attempt_at, id);
"""


@dataclass
class Job:
    id: int
    chat_id: int
    message_id: int
    payload: dict
    state: dict
    attempts: int  # failed attempts so far


class CaptureQueue:
    def __init__(self, path: str | Path) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def enqueue(
        self, chat_id: int, message_id: int, payload: dict, now: float | None = None
    ) -> int | None:
        """Store a job; ``None`` if this message was already queued."""
        now = time.time() if now is None else now
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO captures "
                "(chat_id, message_id, payload, next_attempt_at, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (chat_id, message_id, json.dumps(payload), now, now, now),
            )
            return cursor.lastrowid if cursor.rowcount else None

    def claim(self, now: float | None = None) -> Job | None:
        """Take the oldest due pending job and mark it ``processing``."""
        now = time.time() if now is None else now
        with self._lock:
            row = self._conn.execute(
                "SELECT id, chat_id, message_id, payload, state, attempts FROM captures "
                "WHERE status = 'pending' AND next_attempt_at <= ? ORDER BY id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE captures SET status = 'processing', updated_at = ? WHERE id = ?",
                (now, row[0]),
            )
        return Job(row[0], row[1], row[2], json.loads(row[3]), json.loads(row[4]), row[5])

    def save_state(self, job_id: int, state: dict) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE captures SET state = ?, updated_at = ? WHERE id = ?",
                (json.dumps(state), time.time(), job_id),
            )

    def complete(self, job_id: int, now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            self._conn.execute(
                "UPDATE captures SET status = 'done', last_error = NULL, updated_at = ? "
                "WHERE id = ?",
                (now, job_id),
            )

    def fail(self, job_id: int, error: str, now: float | None = None) -> bool:
        """Record a failed attempt. True if it will be retried, False if given up."""
        now = time.time() if now is None else now
        with self._lock:
            (attempts,) = self._conn.execute(
                "SELECT attempts FROM captures WHERE id = ?", (job_id,)
            ).fetchone()
            attempts += 1
            retry = attempts <= len(RETRY_DELAYS)
            self._conn.execute(
                "UPDATE captures SET status = ?, attempts = ?, next_attempt_at = ?, "
                "last_error = ?, updated_at = ? WHERE id = ?",
                (
                    "pending" if retry else "failed",
                    attempts,
                    now + RETRY_DELAYS[attempts - 1] if retry else now,
                    error[:2000],
                    now,
                    job_id,
                ),
            )
        return retry

    def recover(self, now: float | None = None) -> int:
        """Re-queue jobs left ``processing`` by a crash or restart."""
        now = time.time() if now is None else now
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE captures SET status = 'pending', next_attempt_at = ?, updated_at = ? "
                "WHERE status = 'processing'",
                (now, now),
            )
            return cursor.rowcount

    def prune(self, older_than_seconds: float, now: float | None = None) -> int:
        """Delete finished jobs older than the cutoff (failed ones are kept)."""
        now = time.time() if now is None else now
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM captures WHERE status = 'done' AND updated_at < ?",
                (now - older_than_seconds,),
            )
            return cursor.rowcount

    def counts(self) -> dict[str, int]:
        counts = {"pending": 0, "processing": 0, "done": 0, "failed": 0}
        with self._lock:
            for status, count in self._conn.execute(
                "SELECT status, COUNT(*) FROM captures GROUP BY status"
            ):
                counts[status] = count
        return counts


class CaptureWorker:
    """Single consumer: FIFO, one job at a time, so captures keep their order."""

    def __init__(
        self,
        queue: CaptureQueue,
        process: Callable[[Job], Awaitable[None]],
        on_give_up: Callable[[Job, BaseException], Awaitable[None]],
        poll_interval: float = 5.0,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._queue = queue
        self._process = process
        self._on_give_up = on_give_up
        self._poll_interval = poll_interval
        self._clock = clock
        self._wake = asyncio.Event()

    def notify(self) -> None:
        """Wake the worker now (a job was just enqueued)."""
        self._wake.set()

    async def run_once(self) -> bool:
        """Process one due job, if any. Returns True if a job was handled."""
        job = await asyncio.to_thread(self._queue.claim, self._clock())
        if job is None:
            return False
        log = logger.bind(job_id=job.id, message_id=job.message_id, attempt=job.attempts + 1)
        try:
            await self._process(job)
        except Exception as exc:
            will_retry = await asyncio.to_thread(
                self._queue.fail, job.id, f"{type(exc).__name__}: {exc}", self._clock()
            )
            if will_retry:
                log.warning("Capture failed; will retry", exc_info=True)
            else:
                log.error("Capture failed for good; giving up", exc_info=True)
                try:
                    await self._on_give_up(job, exc)
                except Exception:
                    log.exception("Give-up handler failed")
        else:
            await asyncio.to_thread(self._queue.complete, job.id, self._clock())
        return True

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            # Clear BEFORE looking for work: a notify() that lands after the
            # claim found nothing must still cut the wait short.
            self._wake.clear()
            try:
                if await self.run_once():
                    continue
            except Exception:
                # A queue error (locked/full disk) must not kill the worker, or
                # messages would keep queueing with 👀 and never be processed.
                logger.exception("Capture worker error; retrying after the poll interval")
            waiters = [asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait())]
            try:
                await asyncio.wait(
                    waiters, timeout=self._poll_interval, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                for waiter in waiters:
                    waiter.cancel()
