from __future__ import annotations

import asyncio
import sqlite3

import pytest

from src.capture_queue import RETRY_DELAYS, CaptureQueue, CaptureWorker

NOW = 1_000_000.0


@pytest.fixture
def queue(tmp_path):
    q = CaptureQueue(tmp_path / "captures.sqlite")
    yield q
    q.close()


def _enqueue(queue, message_id: int, chat_id: int = 1, now: float = NOW):
    return queue.enqueue(chat_id, message_id, {"update_id": message_id}, now=now)


# --- CaptureQueue -------------------------------------------------------------


def test_enqueue_dedupes_redelivered_messages(queue):
    assert _enqueue(queue, 10) is not None
    assert _enqueue(queue, 10) is None  # Telegram redelivery after a restart
    assert _enqueue(queue, 10, chat_id=2) is not None


def test_claim_is_fifo_and_marks_processing(queue):
    _enqueue(queue, 1)
    _enqueue(queue, 2)

    first = queue.claim(now=NOW)
    second = queue.claim(now=NOW)

    assert (first.message_id, second.message_id) == (1, 2)
    assert first.payload == {"update_id": 1}
    assert queue.claim(now=NOW) is None
    assert queue.counts()["processing"] == 2


def test_failed_job_is_retried_after_a_backoff(queue):
    _enqueue(queue, 1)
    job = queue.claim(now=NOW)

    will_retry = queue.fail(job.id, "azure 429", now=NOW)

    assert will_retry is True
    assert queue.claim(now=NOW + RETRY_DELAYS[0] - 1) is None
    retried = queue.claim(now=NOW + RETRY_DELAYS[0])
    assert retried.id == job.id
    assert retried.attempts == 1


def test_job_fails_for_good_after_the_last_retry(queue):
    _enqueue(queue, 1)
    now = NOW
    for _ in RETRY_DELAYS:
        job = queue.claim(now=now)
        assert queue.fail(job.id, "boom", now=now) is True
        now += max(RETRY_DELAYS) + 1

    job = queue.claim(now=now)
    assert queue.fail(job.id, "boom", now=now) is False
    assert queue.counts()["failed"] == 1
    assert queue.claim(now=now + 10_000) is None


def test_state_survives_a_retry(queue):
    """The compose result is checkpointed so a retry reuses the same text."""
    _enqueue(queue, 1)
    job = queue.claim(now=NOW)
    queue.save_state(job.id, {"composition": {"bullet": "x"}})
    queue.fail(job.id, "write failed", now=NOW)

    retried = queue.claim(now=NOW + RETRY_DELAYS[0])

    assert retried.state == {"composition": {"bullet": "x"}}


def test_completed_job_is_not_claimed_again(queue):
    _enqueue(queue, 1)
    job = queue.claim(now=NOW)
    queue.complete(job.id, now=NOW)

    assert queue.claim(now=NOW + 10_000) is None
    assert queue.counts()["done"] == 1


def test_recover_requeues_jobs_interrupted_by_a_crash(tmp_path):
    path = tmp_path / "captures.sqlite"
    q = CaptureQueue(path)
    _enqueue(q, 1)
    q.claim(now=NOW)
    q.close()

    reopened = CaptureQueue(path)
    assert reopened.recover(now=NOW) == 1
    assert reopened.claim(now=NOW).message_id == 1
    reopened.close()


def test_prune_removes_old_done_jobs_only(queue):
    _enqueue(queue, 1)
    _enqueue(queue, 2)
    done = queue.claim(now=NOW)
    queue.complete(done.id, now=NOW)

    removed = queue.prune(older_than_seconds=60, now=NOW + 61)

    assert removed == 1
    assert queue.counts()["pending"] == 1


# --- CaptureWorker ------------------------------------------------------------


class Recorder:
    def __init__(self, failures: int = 0):
        self.failures = failures
        self.processed: list[int] = []
        self.gave_up: list[tuple[int, str]] = []

    async def process(self, job):
        self.processed.append(job.message_id)
        if self.failures:
            self.failures -= 1
            raise RuntimeError("transient")

    async def give_up(self, job, exc):
        self.gave_up.append((job.message_id, str(exc)))


def _worker(queue, recorder, clock):
    return CaptureWorker(queue, recorder.process, recorder.give_up, clock=clock)


@pytest.mark.asyncio
async def test_worker_processes_and_completes_a_job(queue):
    rec = Recorder()
    _enqueue(queue, 1)

    did_work = await _worker(queue, rec, lambda: NOW).run_once()

    assert did_work is True
    assert rec.processed == [1]
    assert queue.counts()["done"] == 1


@pytest.mark.asyncio
async def test_worker_schedules_a_retry_on_failure(queue):
    rec = Recorder(failures=1)
    _enqueue(queue, 1)
    clock = {"now": NOW}
    worker = _worker(queue, rec, lambda: clock["now"])

    await worker.run_once()
    assert queue.counts()["pending"] == 1
    assert await worker.run_once() is False  # not due yet

    clock["now"] += RETRY_DELAYS[0]
    await worker.run_once()
    assert rec.processed == [1, 1]
    assert queue.counts()["done"] == 1
    assert rec.gave_up == []


@pytest.mark.asyncio
async def test_worker_gives_up_after_the_last_attempt(queue):
    rec = Recorder(failures=99)
    _enqueue(queue, 1)
    clock = {"now": NOW}
    worker = _worker(queue, rec, lambda: clock["now"])

    for _ in range(len(RETRY_DELAYS) + 1):
        await worker.run_once()
        clock["now"] += max(RETRY_DELAYS) + 1

    assert len(rec.processed) == len(RETRY_DELAYS) + 1
    assert rec.gave_up == [(1, "transient")]
    assert queue.counts()["failed"] == 1


@pytest.mark.asyncio
async def test_worker_run_wakes_on_notify_and_stops(queue):
    rec = Recorder()
    worker = CaptureWorker(queue, rec.process, rec.give_up, poll_interval=30)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))

    await asyncio.sleep(0.05)
    _enqueue(queue, 7, now=0)  # due immediately under the real clock
    worker.notify()
    for _ in range(100):
        if rec.processed:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert rec.processed == [7]


@pytest.mark.asyncio
async def test_worker_survives_a_queue_error(queue, monkeypatch):
    """A transient SQLite error must not kill the worker (messages would pile up forever)."""
    rec = Recorder()
    worker = CaptureWorker(queue, rec.process, rec.give_up, poll_interval=0.01)
    real_claim = queue.claim
    calls = {"n": 0}

    def flaky_claim(now=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real_claim(now)

    monkeypatch.setattr(queue, "claim", flaky_claim)
    _enqueue(queue, 9, now=0)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for _ in range(200):
        if rec.processed:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await asyncio.wait_for(task, timeout=2)

    assert rec.processed == [9]
