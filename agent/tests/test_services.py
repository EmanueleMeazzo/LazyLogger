from __future__ import annotations

from datetime import UTC, datetime, timedelta

from src.services import SessionTracker

START = datetime(2026, 8, 14, 10, 0, tzinfo=UTC)


def test_keeps_session_within_idle_window():
    """Messages in quick succession share one thread, so the agent has context."""
    sessions = SessionTracker(idle_minutes=30)

    a = sessions.thread_id(42, START)
    b = sessions.thread_id(42, START + timedelta(minutes=29))

    assert a == b
    assert a.startswith("42:")


def test_rolls_after_idle_gap():
    sessions = SessionTracker(idle_minutes=30)

    a = sessions.thread_id(42, START)
    b = sessions.thread_id(42, START + timedelta(minutes=31))

    assert a != b


def test_idle_window_slides_with_each_message():
    """The gap is measured from the last message, not the session start."""
    sessions = SessionTracker(idle_minutes=30)

    a = sessions.thread_id(42, START)
    for step in range(1, 5):
        current = sessions.thread_id(42, START + timedelta(minutes=20 * step))

    assert current == a


def test_rolls_on_local_date_change(monkeypatch):
    """A new day starts a new session even inside the idle window."""
    monkeypatch.setenv("USER_TIMEZONE", "Europe/Rome")
    sessions = SessionTracker(idle_minutes=30)
    # 23:50 and 00:05 Rome time — 15 minutes apart, but different local dates.
    a = sessions.thread_id(42, datetime(2026, 8, 14, 21, 50, tzinfo=UTC))
    b = sessions.thread_id(42, datetime(2026, 8, 14, 22, 5, tzinfo=UTC))

    assert a != b


def test_separates_chats():
    sessions = SessionTracker(idle_minutes=30)

    a = sessions.thread_id(1, START)
    b = sessions.thread_id(2, START)

    assert a != b
    assert a.startswith("1:") and b.startswith("2:")


def test_a_retried_older_message_does_not_rewind_the_session_clock():
    """Queued jobs can be processed late; last-seen must only move forward."""
    sessions = SessionTracker(idle_minutes=30)

    a = sessions.thread_id(42, START + timedelta(minutes=20))
    sessions.thread_id(42, START)  # an older job retried after a newer one
    b = sessions.thread_id(42, START + timedelta(minutes=45))

    assert a == b
